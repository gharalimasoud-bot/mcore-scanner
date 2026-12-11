import asyncio
import logging
import time

from app.core.database import get_db
from app.exchange.toobit import ToobitClient, market_snapshot
from app.market.candle_cache import update_candle_cache, backfill_candle_range
from app.market.candles import INTERVAL_MS
from app.market.candle_repository import load_closed_candles_after
from app.signals.market_analyzer import analyze_symbol
from app.watchlist.service import get_watchlist
from app.signals.evaluation_repository import (
    get_due_evaluation_symbols, save_evaluation,
)


logger = logging.getLogger("mcore.data_engine")

BULK_INTERVALS = ("5m", "15m", "1h", "4h", "1d")

INITIAL_LIMIT = 200
CONCURRENCY = 20
EVALUATION_CONCURRENCY = 4

CYCLE_DELAY_SECONDS = 0.12
MARKET_REFRESH_SECONDS = 300
RETRY_DELAY_SECONDS = 30


def get_waiting_symbols():
    """Symbols needing 1m data for v0.93 retests or active paper trades."""
    with get_db() as db:
        rows = db.execute("""
            SELECT symbol FROM ob_setups WHERE status='WAITING_1M_RETEST'
            UNION
            SELECT symbol FROM v093_trades WHERE status='ACTIVE'
            ORDER BY symbol
        """).fetchall()
    return [row["symbol"] for row in rows]


def get_stale_symbols(
    interval,
    symbols,
    server_time,
    retry_after,
    now,
):
    if not symbols:
        return []

    duration = INTERVAL_MS[interval]
    latest_closed_open = (
        (server_time // duration) * duration
    ) - duration

    placeholders = ",".join("?" for _ in symbols)

    with get_db() as db:
        rows = db.execute(
            f"""
            SELECT symbol, MAX(timestamp) AS last_timestamp
            FROM candles
            WHERE interval = ?
              AND symbol IN ({placeholders})
            GROUP BY symbol
            """,
            [interval, *symbols],
        ).fetchall()

    last_by_symbol = {
        row["symbol"]: row["last_timestamp"]
        for row in rows
    }

    stale = []

    for symbol in symbols:
        if retry_after.get((symbol, interval), 0) > now:
            continue

        last_timestamp = last_by_symbol.get(symbol)

        if (
            last_timestamp is None
            or last_timestamp < latest_closed_open
        ):
            stale.append((
                last_timestamp if last_timestamp is not None else -1,
                symbol,
            ))

    stale.sort(key=lambda item: (item[0], item[1]))

    return [symbol for _, symbol in stale]




class DataEngine:
    def __init__(self):
        self.api = ToobitClient()
        self.semaphore = asyncio.Semaphore(CONCURRENCY)

        self.contracts = []
        self.last_market_refresh = 0
        self.last_1m_bucket = None
        self.last_v093_gap_repair = 0.0
        self.last_v093_strategy_cycle = 0.0

        self.retry_after = {}
        self.evaluation_attempted = {}
        self.running = False

    async def close(self):
        await self.api.close()

    async def fetch_market(self, server_time):
        snapshot = await market_snapshot(
            api=self.api,
            server_time=server_time,
        )

        self.contracts = snapshot["contracts"]
        self.last_market_refresh = time.monotonic()

        logger.info(
            "Market refreshed | contracts=%s | priced=%s",
            snapshot["crypto_usdt_contracts"],
            snapshot["priced_contracts"],
        )

    async def update_one(self, symbol, interval, server_time):
        key = (symbol, interval)

        if self.retry_after.get(key, 0) > time.monotonic():
            return None

        async with self.semaphore:
            try:
                initial_start_time = None
                if interval == "1m":
                    with get_db() as db:
                        cursor_row = db.execute("SELECT last_timestamp FROM v093_runtime_cursor WHERE symbol=? AND interval='1m'",
                                               (symbol,)).fetchone()
                    if cursor_row:
                        initial_start_time = int(cursor_row["last_timestamp"]) + INTERVAL_MS["1m"]
                    else:
                        initial_start_time = None

                result = await update_candle_cache(
                    symbol=symbol,
                    interval=interval,
                    initial_limit=INITIAL_LIMIT,
                    api=self.api,
                    server_time=server_time,
                    initial_start_time=initial_start_time,
                )

                self.retry_after.pop(key, None)
                return result

            except Exception:
                self.retry_after[key] = (
                    time.monotonic() + RETRY_DELAY_SECONDS
                )

                logger.exception(
                    "Candle update failed | %s | %s",
                    symbol,
                    interval,
                )

                return None

    def build_bulk_queue(self, server_time):
        symbols = [
            item["symbol"] for item in self.contracts
        ]

        now = time.monotonic()

        return {
            interval: get_stale_symbols(
                interval,
                symbols,
                server_time,
                self.retry_after,
                now,
            )
            for interval in BULK_INTERVALS
        }

    def select_bulk_tasks(self, queues):
        tasks = []

        while any(queues[interval] for interval in BULK_INTERVALS):
            for interval in BULK_INTERVALS:
                if queues[interval]:
                    tasks.append((queues[interval].pop(0), interval))

        return tasks

    async def update_bulk_data(self, server_time):
        queues = self.build_bulk_queue(server_time)
        tasks = self.select_bulk_tasks(queues)

        if not tasks:
            return

        logger.info(
            "Bulk batch started | requests=%s",
            len(tasks),
        )

        results = await asyncio.gather(
            *[
                self.update_one(symbol, interval, server_time)
                for symbol, interval in tasks
            ]
        )

        successful = sum(
            result is not None for result in results
        )

        logger.info(
            "Bulk batch completed | successful=%s/%s",
            successful,
            len(tasks),
        )


    async def evaluate_due_symbols(self, server_time):
        symbols = [item["symbol"] for item in self.contracts]
        due = get_due_evaluation_symbols(
            symbols,
            attempted=self.evaluation_attempted,
            server_time=server_time,
        )

        if not due:
            return

        logger.info(
            "Market evaluation started | due_symbols=%s",
            len(due),
        )

        semaphore = asyncio.Semaphore(EVALUATION_CONCURRENCY)

        async def evaluate_one(symbol, source_timestamp):
            async with semaphore:
                try:
                    result = await asyncio.to_thread(
                        analyze_symbol, symbol, server_time
                    )

                    if result.get("status") == "EVALUATED":
                        actual_source_timestamp = result.get("source_timestamp")

                        if actual_source_timestamp == source_timestamp:
                            await asyncio.to_thread(
                                save_evaluation,
                                symbol,
                                server_time,
                                result,
                                actual_source_timestamp,
                            )
                        else:
                            logger.warning(
                                "Evaluation timestamp mismatch | symbol=%s expected=%s actual=%s",
                                symbol,
                                source_timestamp,
                                actual_source_timestamp,
                            )

                    if result.get("status") != "EVALUATED":
                        self.evaluation_attempted[symbol] = source_timestamp
                    elif result.get("source_timestamp") == source_timestamp:
                        self.evaluation_attempted[symbol] = source_timestamp

                    return result.get("status", "UNKNOWN")

                except Exception:
                    logger.exception(
                        "Market evaluation failed | %s", symbol
                    )
                    return "ERROR"

        results = await asyncio.gather(*[
            evaluate_one(symbol, timestamp)
            for symbol, timestamp in due
        ])

        saved = results.count("EVALUATED")
        logger.info(
            "Market evaluation completed | saved=%s | skipped=%s | errors=%s",
            saved,
            len(results) - saved - results.count("ERROR"),
            results.count("ERROR"),
        )

    async def update_v093_1m_data(self, server_time):
        current_bucket = server_time // INTERVAL_MS["1m"]
        if self.last_1m_bucket == current_bucket:
            return
        symbols = get_waiting_symbols()
        self.last_1m_bucket = current_bucket
        if not symbols:
            return
        results = await asyncio.gather(*[
            self.update_one(symbol, "1m", server_time) for symbol in symbols
        ])
        logger.info("v0.93 1m refresh | symbols=%s | successful=%s",
                    len(symbols), sum(result is not None for result in results))

    async def repair_v093_gaps(self, server_time):
        """Repair the first missing closed candle before strategy cursors advance."""
        now = time.monotonic()
        if now - self.last_v093_gap_repair < 60:
            return
        self.last_v093_gap_repair = now
        from app.trading.v093_service import _runtime_cursor
        with get_db() as db:
            m5_rows = db.execute("SELECT symbol,last_timestamp FROM v093_runtime_cursor WHERE interval='5m'").fetchall()
            setup_rows = db.execute("""SELECT symbol,created_at_ms,last_5m_processed_ms FROM ob_setups
                WHERE status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')""").fetchall()
            active_symbols = [r[0] for r in db.execute("""SELECT symbol FROM ob_setups WHERE status='WAITING_1M_RETEST'
                UNION SELECT symbol FROM v093_trades WHERE status='ACTIVE'""").fetchall()]
        tasks = []
        # 5m gaps affect live Watchlist scanning and existing pending setups.
        for row in m5_rows:
            symbol, cursor = row["symbol"], int(row["last_timestamp"])
            candles = load_closed_candles_after(symbol, "5m", server_time, cursor, limit=500)
            gap = self._first_gap(candles, cursor, INTERVAL_MS["5m"])
            if gap:
                tasks.append((symbol, "5m", gap[0], gap[1]))
        # Per-setup cursors remain active even after a symbol leaves Watchlist.
        seen_5m = set()
        for row in setup_rows:
            symbol = row["symbol"]
            cursor = row["last_5m_processed_ms"]
            if cursor is None:
                cursor = int(row["created_at_ms"]) - INTERVAL_MS["5m"]
            key = (symbol, int(cursor))
            if key in seen_5m:
                continue
            seen_5m.add(key)
            candles = load_closed_candles_after(symbol, "5m", server_time, int(cursor), limit=500)
            gap = self._first_gap(candles, int(cursor), INTERVAL_MS["5m"])
            if gap:
                tasks.append((symbol, "5m", gap[0], gap[1]))
        # 1M gaps must be repaired before retest/stop/target replay.
        for symbol in set(active_symbols):
            cursor = _runtime_cursor(symbol, "1m")
            if cursor is None:
                continue
            candles = load_closed_candles_after(symbol, "1m", server_time, cursor, limit=500)
            gap = self._first_gap(candles, cursor, INTERVAL_MS["1m"])
            if gap:
                tasks.append((symbol, "1m", gap[0], gap[1]))
        tasks = list(dict.fromkeys(tasks))
        if not tasks:
            return
        semaphore = asyncio.Semaphore(8)
        async def repair(item):
            symbol, interval, start, end = item
            async with semaphore:
                try:
                    return await backfill_candle_range(symbol, interval, start, end,
                                                      self.api, server_time)
                except Exception:
                    logger.exception("v0.93 gap repair failed | %s | %s", symbol, interval)
                    return False
        results = await asyncio.gather(*[repair(t) for t in tasks])
        logger.info("v0.93 gap repair | ranges=%s | repaired=%s",
                    len(tasks), sum(bool(x) for x in results))

    @staticmethod
    def _first_gap(candles, cursor, duration):
        expected = int(cursor) + int(duration)
        for candle in candles:
            if int(candle.timestamp) != expected:
                if int(candle.timestamp) > expected:
                    return expected, int(candle.timestamp)
                continue
            expected += int(duration)
        return None

    async def run_cycle(self):
        server = await self.api.server_time()
        server_time = int(server["serverTime"])

        if (
            not self.contracts
            or time.monotonic() - self.last_market_refresh
            >= MARKET_REFRESH_SECONDS
        ):
            await self.fetch_market(server_time)

        await self.update_bulk_data(server_time)

        # Strategy work runs on a short cadence rather than every data-engine
        # loop; market refresh remains unchanged. Startup history is context,
        # never a strategy replay.
        if time.monotonic() - self.last_v093_strategy_cycle >= 5.0:
            self.last_v093_strategy_cycle = time.monotonic()
            from app.trading.v093_service import (
                initialize_live_cursors, process_new_5m_bos,
                process_new_5m_candles, process_new_1m_candles,
                expire_unactivated_setups, record_equity_snapshot,
            )
            # The Watchlist UI and OB scanner share one authoritative symbol set.
            watchlist_symbols = [row["symbol"] for row in get_watchlist()]
            initialize_live_cursors(watchlist_symbols, server_time)
            await self.update_v093_1m_data(server_time)
            await self.repair_v093_gaps(server_time)
            expire_unactivated_setups(server_time)
            await self.evaluate_due_symbols(server_time)
            process_new_5m_bos(watchlist_symbols, server_time)
            # Existing setups/trades keep running even if their symbol leaves Watchlist.
            process_new_5m_candles(watchlist_symbols, server_time)
            process_new_1m_candles(watchlist_symbols, server_time)
            record_equity_snapshot(server_time)
        await self.evaluate_due_symbols(server_time)

    async def run_forever(self):
        self.running = True
        logger.info("M-CORE DATA ENGINE STARTED")

        try:
            while self.running:
                started = time.monotonic()

                try:
                    await self.run_cycle()
                except Exception:
                    logger.exception("Data engine cycle failed")

                elapsed = time.monotonic() - started

                await asyncio.sleep(
                    max(0.01, CYCLE_DELAY_SECONDS - elapsed)
                )

        finally:
            await self.close()
            logger.info("M-CORE DATA ENGINE STOPPED")


async def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )

    engine = DataEngine()
    await engine.run_forever()


if __name__ == "__main__":
    asyncio.run(main())
