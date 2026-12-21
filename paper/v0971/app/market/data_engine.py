import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
import multiprocessing
import json
import logging
import os
from math import isfinite
import time

from app.core.database import get_db
from app.exchange.toobit import ToobitClient, market_snapshot
from app.exchange.toobit_ws import ToobitMarketWebSocket
from app.market.candle_cache import update_candle_cache, backfill_candle_range
from app.market.candles import INTERVAL_MS
from app.market.live_prices import LivePrices
from app.strategy.native_mode import NATIVE, REQUIRED_TFS
from app.market.candle_repository import load_closed_candles_after
from app.signals.evaluation_repository import (
    get_due_evaluation_symbols, get_evaluation_for_source,
    cached_evaluation, compute_evaluation, publish_evaluation,
)


logger = logging.getLogger("mcore.data_engine")
execution_log = logging.getLogger("uvicorn.error.mcore.execution")

BULK_INTERVALS = REQUIRED_TFS

INITIAL_LIMIT = 200
CONCURRENCY = 20
EVALUATION_CONCURRENCY = 4

CYCLE_DELAY_SECONDS = 0.12
MARKET_REFRESH_SECONDS = 300
RETRY_DELAY_SECONDS = 30


def verification_symbols():
    with get_db() as db:
        active = {r[0] for r in db.execute("SELECT symbol FROM v093_trades WHERE status='ACTIVE'")}
        waiting = {r[0] for r in db.execute("SELECT symbol FROM ob_setups WHERE status='WAITING_1M_RETEST'")}
    return active, waiting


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

    with get_db() as db:
        rows = db.execute(
            f"""
            WITH requested(symbol) AS (SELECT value FROM json_each(?))
            SELECT requested.symbol,
                (SELECT timestamp FROM candles WHERE symbol=requested.symbol AND interval=?
                 ORDER BY timestamp DESC LIMIT 1) AS last_timestamp
            FROM requested
            """,
            [json.dumps(symbols), interval],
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
        self.native_boot_ms = time.time_ns() // 1_000_000
        self.native_symbols = frozenset()
        self.native_quote_symbols = frozenset()
        self.native_price_ticks = {}
        self.native_admission = NATIVE and os.environ.get("MCORE_NATIVE_ADMISSION", "0") == "1"
        self.native_risk_fraction = 0.25
        self.semaphore = asyncio.Semaphore(CONCURRENCY)

        self.contracts = []
        self.last_market_refresh = 0
        self.minute_semaphore = asyncio.Semaphore(CONCURRENCY)
        self.minute_lock = asyncio.Lock()
        self.minute_task = None
        self.ready_5m_bucket = None
        self.minute_receipts = {}
        self.last_v093_gap_repair = float("-inf")
        self.v093_gap_repair_status = {
            'failed_5m_symbols': set(),
            'failed_1m_symbols': set(),
            'missing_1m_cursor_symbols': set(),
        }
        self.last_v093_strategy_cycle = 0.0

        self.retry_after = {}
        self.inflight_updates = set()
        self.evaluation_attempted = {}
        self.running = False
        self.ws_client = None
        self.ws_task = None
        self.live_prices = LivePrices()
        self.dynamic_task = None
        self.check_task = None
        self.check_errors = 0
        self.last_check_error = None
        self.pending_prices = {}
        self.pending_books = {}
        self.book_event_times = {}
        self.book_sizes = {}
        self.execution_books = {}
        if NATIVE:
            self.live_prices.books = self.execution_books
        self.pending_klines = {}
        self.flush_task = None
        self.equity_task = None
        self.price_flush_ms = None
        self.performance_samples = {name: deque(maxlen=4096) for name in (
            'book_processing_ms','book_receipt_to_done_ms','book_venue_to_receipt_ms',
            'price_flush_ms','bulk_ms','priority_15m_ms','evaluation_ms')}
        self.last_priority_check = 0.0
        self.execution_queue = asyncio.Queue(maxsize=256)
        self.execution_task = None
        self.execution_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcore-execution") if NATIVE else None
        self.execution_backpressure = 0
        self.execution_errors = 0
        self.execution_batches = 0
        self.execution_messages = 0
        self.execution_expired_messages = 0
        self.execution_queue_high_water = 0
        self.connection_generation = 0
        self.performance_samples["execution_queue_ms"] = deque(maxlen=4096)
        self.performance_samples["event_loop_lag_ms"] = deque(maxlen=4096)
        self.lag_task = None
        self.bulk_task = None
        self.bulk_server_time = None
        self.evaluation_pool = None
        self.evaluation_process_jobs = 0
        self.evaluation_process_errors = 0
        self.performance_samples['evaluation_worker_ms'] = deque(maxlen=4096)
        self.performance_samples["cache_to_sse_ms"] = self.live_prices.cache_to_sse
        self.performance_samples["receipt_to_cache_ms"] = deque(maxlen=4096)
        self.performance_samples['quote_write_ms'] = deque(maxlen=4096)

    def book_coverage_snapshot(self, now):
        symbols=set(self.native_symbols)
        stamps=dict(self.book_event_times)
        received=dict(self.execution_books)
        ages=[now-stamps[s] for s in symbols if s in stamps]
        live = self.live_prices
        return {"book_feed_age_ms": now-live.feed_ms if live.feed_ms else None,
                "snapshot_errors": self.check_errors, "last_snapshot_error": self.last_check_error,
                "verified_5s": sum(0 <= now-q[3] < 5000 for q in tuple(live.verified.values())),
                "eligible":len(symbols),"never_seen_since_connect":sum(s not in stamps for s in symbols),
                "venue_age_0_5s":sum(0<=age<=5000 for age in ages),
                "venue_age_5_30s":sum(5000<age<=30000 for age in ages),
                "venue_age_30_120s":sum(30000<age<=120000 for age in ages),
                "venue_age_over_120s":sum(age>120000 for age in ages),
                "future_venue_timestamp":sum(age<0 for age in ages),
                "receipt_fresh_5s":sum(s in received and 0<=now-received[s][3]<=5000 for s in symbols)}

    def performance_snapshot(self):
        result = {}
        for name, samples in self.performance_samples.items():
            ordered = sorted(tuple(samples))
            if ordered:
                result[name] = {"count":len(ordered),
                    **{f"p{p}":round(ordered[int((len(ordered)-1)*p/100)],2) for p in (50,95,99)},
                    "max":round(ordered[-1],2)}
        return result

    async def monitor_loop_lag(self):
        while self.running:
            start = time.monotonic()
            await asyncio.sleep(.2)
            self.performance_samples["event_loop_lag_ms"].append(max(0,(time.monotonic()-start-.2)*1000))

    def _execute_fifo_batch(self, items):
        """One executor dispatch, sequential original messages, no conflation."""
        from app.trading.native_execution import process_native_books
        results=[]
        for books, previous, received, generation in items:
            started=time.perf_counter()
            queued=max(0,time.time_ns()/1_000_000-received)
            allow=self.native_admission and generation==self.connection_generation and self.running
            expired=all(not 0<=time.time_ns()/1_000_000-book[3]<=5000 for book in books.values())
            error=False
            try:
                process_native_books(books,previous,received,allow,self.native_risk_fraction,
                                     live=True,eligible_symbols=self.native_symbols,
                                     price_ticks=self.native_price_ticks,
                                     connected=lambda: generation==self.connection_generation,
                                     valid_symbol=lambda s: received > self.live_prices.invalidated.get(s, -1))
            except Exception:
                error=True
                logger.exception("Native execution batch failed")
            results.append((queued,(time.perf_counter()-started)*1000,
                            time.time_ns()/1_000_000-received,error,expired))
        return results

    async def native_execution_worker(self):
        loop=asyncio.get_running_loop()
        while True:
            first=await self.execution_queue.get()
            if first is None:
                self.execution_queue.task_done()
                return
            items=[first]
            stopping=False
            for _ in range(31):
                try:
                    item=self.execution_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if item is None:
                    stopping=True
                    break
                items.append(item)
            try:
                results=await loop.run_in_executor(self.execution_pool,self._execute_fifo_batch,items)
                self.execution_batches+=1
                self.execution_messages+=len(items)
                for queued,processing,done,error,expired in results:
                    self.execution_errors+=int(error)
                    self.execution_expired_messages+=int(expired)
                    self.performance_samples["execution_queue_ms"].append(queued)
                    self.performance_samples["book_processing_ms"].append(processing)
                    self.performance_samples["book_receipt_to_done_ms"].append(done)
            finally:
                for _ in items:
                    self.execution_queue.task_done()
                if stopping:
                    self.execution_queue.task_done()
            if stopping:
                return

    def _on_ws_connection(self, connected):
        self.live_prices.set_connected(connected)
        if not connected:
            self.connection_generation += 1
            self.book_event_times.clear()
            self.book_sizes.clear()
            self.execution_books.clear()

    async def _on_ws_message(self, payload):
        topic = payload.get("topic")
        data = payload.get("data")
        now_ms = (self.ws_client.last_message_ms if self.ws_client else None) or time.time_ns() // 1_000_000
        items = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
        if topic == "wholeBookTicker":
            from app.trading.v093_service import fresh_quote

            books = {}
            live = self.live_prices
            if items:
                live.feed_ms = now_ms
            for item in items:
                try:
                    symbol = item.get("s")
                    if NATIVE and symbol not in self.native_quote_symbols:
                        continue
                    bid, ask = float(item.get("b") or 0), float(item.get("a") or 0)
                    event_ms = int(item.get("E") or payload.get("sendTime") or (0 if NATIVE else now_ms))
                except (AttributeError, TypeError, ValueError):
                    continue
                if (not isinstance(symbol, str) or not isfinite(bid) or not isfinite(ask)
                        or not 0 < bid <= ask or not fresh_quote(event_ms, now_ms, now_ms)
                        or event_ms < self.book_event_times.get(symbol, 0)):
                    continue
                if NATIVE:
                    try:
                        stamp = int(item.get("t") or event_ms)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if not 0 < stamp <= event_ms or stamp < live.watermark.get(symbol, 0):
                        continue
                    if now_ms-event_ms > 5000 or now_ms-stamp > 5000:
                        continue
                    if (stamp == live.watermark.get(symbol) and symbol in self.execution_books
                            and self.execution_books[symbol][:2] == (bid, ask)):
                        continue
                    live.watermark[symbol] = stamp
                if NATIVE and symbol in books:
                    await self._publish_books(books, now_ms)
                    books = {}
                if NATIVE:
                    old = self.execution_books.get(symbol)
                    sizes = item.get("bq"), item.get("aq")
                    if old and old[:2] == (bid, ask) and self.book_sizes.get(symbol) == sizes:
                        # Neither price nor displayed size changed. A new envelope
                        # is not an executable market event or a new retest.
                        self.book_event_times[symbol] = event_ms
                        continue
                    self.book_sizes[symbol] = sizes
                    if old and old[:3] == (bid, ask, event_ms):
                        continue
                    live.verified.pop(symbol, None)
                    if old and old[:2] != (bid, ask):
                        live.changed_at[symbol] = stamp
                self.book_event_times[symbol] = event_ms
                self.pending_books[symbol] = (symbol, bid, ask, now_ms)
                books[symbol] = (bid, ask, event_ms, now_ms)
            if books:
                await self._publish_books(books, now_ms)
        elif topic == "wholeRealTime":
            quotes = {}
            ticks = []
            for item in items:
                try:
                    symbol = item.get("s")
                    if NATIVE and symbol not in self.native_quote_symbols:
                        continue
                    price = float(item.get("c") or 0)
                    event_ms = int(item.get("E") or payload.get("sendTime") or 0) or None
                except (AttributeError, TypeError, ValueError):
                    continue
                if not isinstance(symbol, str) or not isfinite(price) or price <= 0:
                    continue
                old = quotes.get(symbol) or self.live_prices.quotes.get(symbol)
                if old and event_ms is not None and old[1] is not None and event_ms < old[1]:
                    continue
                quotes[symbol] = (price, event_ms, now_ms)
                if not NATIVE and old and old[0] != price:
                    ticks.append((symbol, old, quotes[symbol]))
                self.pending_prices[symbol] = (symbol, price, event_ms or now_ms, now_ms, now_ms)
            self.live_prices.update(quotes)
            if quotes and not NATIVE:
                from app.trading.v093_service import process_entry_ticks, process_fallback_quotes
                await asyncio.to_thread(process_fallback_quotes, quotes)
                await asyncio.to_thread(process_entry_ticks, ticks)
        elif isinstance(topic, str) and (topic == "kline" or topic.startswith("kline_")):
            interval = (payload.get("params") or {}).get("klineType") or topic.removeprefix("kline_")
            for item in items:
                symbol = item.get("s") or payload.get("symbol")
                if symbol and (not NATIVE or symbol in self.native_symbols):
                    ts = int(item.get("t") or 0)
                    values = tuple(float(item.get(key) or 0) for key in ("o", "h", "l", "c", "v"))
                    key = (symbol, interval)
                    old = self.pending_klines.get(key)
                    if old is None or ts >= old[2]:
                        self.pending_klines[key] = (symbol, interval, ts, *values, now_ms)

    async def _publish_books(self, books, now_ms):
        from app.trading.v093_service import process_hard_loss_quotes
        previous = {symbol:self.execution_books.get(symbol) for symbol in books}
        self.execution_books.update(books)
        if NATIVE:
            cached = time.time_ns() // 1_000_000
            self.performance_samples["receipt_to_cache_ms"].append(cached-now_ms)
            self.live_prices.marks.update(books)
            self.live_prices.cached_at.update(dict.fromkeys(books, cached))
            self.live_prices.book_changed()
            self.performance_samples["book_venue_to_receipt_ms"].append(max(now_ms-book[2] for book in books.values()))
            if self.execution_queue.full():
                self.execution_backpressure += 1
            # FIFO, bounded backpressure, no tick conflation or silent dropping.
            await self.execution_queue.put((books, previous, now_ms, self.connection_generation))
            self.execution_queue_high_water=max(self.execution_queue_high_water,self.execution_queue.qsize())
        else:
            await asyncio.to_thread(process_hard_loss_quotes, books)

    @staticmethod
    def _persist_quotes(prices, books, klines):
        with get_db() as db:
            db.executemany("""INSERT INTO market_tickers
                (symbol,last_price,event_time_ms,updated_at_ms,price_received_at_ms)
                VALUES (?,?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET last_price=excluded.last_price,
                event_time_ms=excluded.event_time_ms,price_received_at_ms=excluded.price_received_at_ms
                WHERE excluded.event_time_ms>=market_tickers.event_time_ms OR market_tickers.last_price IS NULL""",
                prices.values())
            db.executemany("""INSERT INTO market_tickers(symbol,bid,ask,event_time_ms,updated_at_ms)
                VALUES(?,?,?,0,?) ON CONFLICT(symbol) DO UPDATE SET bid=excluded.bid,ask=excluded.ask,
                updated_at_ms=excluded.updated_at_ms""", books.values())
            db.executemany("""INSERT INTO live_klines
                (symbol,interval,timestamp,open,high,low,close,volume,updated_at_ms)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(symbol,interval) DO UPDATE SET
                timestamp=excluded.timestamp,open=excluded.open,high=excluded.high,low=excluded.low,
                close=excluded.close,volume=excluded.volume,updated_at_ms=excluded.updated_at_ms
                WHERE excluded.timestamp>=live_klines.timestamp""", klines.values())

    async def flush_quotes(self):
        while self.running:
            await asyncio.sleep(0.025 if NATIVE else 0.10)
            prices, books, klines = self.pending_prices, self.pending_books, self.pending_klines
            if not (prices or books or klines):
                continue
            self.pending_prices, self.pending_books, self.pending_klines = {}, {}, {}
            try:
                started=time.perf_counter()
                await asyncio.to_thread(self._persist_quotes, prices, books, klines)
                self.performance_samples['quote_write_ms'].append((time.perf_counter()-started)*1000)
                if prices:
                    self.price_flush_ms = time.time_ns() // 1_000_000 - min(row[-1] for row in prices.values())
                    self.performance_samples['price_flush_ms'].append(self.price_flush_ms)
            except Exception:
                logger.exception("Could not persist live quotes")
                self.pending_prices = prices | self.pending_prices
                self.pending_books = books | self.pending_books
                self.pending_klines = klines | self.pending_klines

    async def native_equity_loop(self):
        from app.trading.v093_service import record_native_live_equity
        while self.running:
            try:
                await asyncio.to_thread(record_native_live_equity)
            except Exception:
                logger.exception('Live equity snapshot failed')
            await asyncio.sleep(.8)

    async def close(self):
        started=time.monotonic()
        self.running = False
        logger.info("Engine shutdown started")
        if self.ws_task and not self.ws_task.done():
            self.ws_client.stop()
            self.ws_task.cancel()
            await asyncio.gather(self.ws_task, return_exceptions=True)
        if self.bulk_task:
            self.bulk_task.cancel()
            await asyncio.gather(self.bulk_task, return_exceptions=True)
            self.bulk_task = None
        # Drain execution before waiting for the read-only scoring process.
        # No queued entry may open after running is cleared.
        if self.execution_task:
            await self.execution_queue.put(None)
            await self.execution_task
            self.execution_task = None
        if self.execution_pool:
            self.execution_pool.shutdown(wait=True)
            self.execution_pool = None
        if self.evaluation_pool is not None:
            pool,self.evaluation_pool=self.evaluation_pool,None
            await asyncio.to_thread(pool.shutdown,wait=True,cancel_futures=True)
        if self.equity_task:
            await asyncio.gather(self.equity_task, return_exceptions=True)
            self.equity_task = None
        if self.dynamic_task:
            await asyncio.gather(self.dynamic_task, return_exceptions=True)
            self.dynamic_task = None
        if self.check_task:
            self.check_task.cancel()
            await asyncio.gather(self.check_task, return_exceptions=True)
            self.check_task = None
        if self.lag_task:
            self.lag_task.cancel()
            await asyncio.gather(self.lag_task, return_exceptions=True)
            self.lag_task = None
        if self.minute_task:
            self.minute_task.cancel()
            await asyncio.gather(self.minute_task, return_exceptions=True)
        if self.flush_task:
            await self.flush_task
        if self.pending_prices or self.pending_books or self.pending_klines:
            await asyncio.to_thread(self._persist_quotes,self.pending_prices,self.pending_books,self.pending_klines)
        await self.api.close()
        logger.info("Engine shutdown completed | elapsed_ms=%.1f",(time.monotonic()-started)*1000)

    async def fetch_market(self, server_time):
        snapshot = await market_snapshot(
            api=self.api,
            server_time=server_time,
        )

        if NATIVE:
            contracts = snapshot["contracts"]
            eligible = frozenset(c["symbol"] for c in contracts)
            if "BTC-SWAP-USDT" not in eligible:
                raise RuntimeError("Invalid native market snapshot: BTC missing")
            with get_db() as db:
                held = frozenset(row["symbol"] for row in db.execute(
                    "SELECT DISTINCT symbol FROM v093_trades WHERE status='ACTIVE'"))
            ticks = {symbol: self.native_price_ticks[symbol] for symbol in held
                     if symbol not in eligible and symbol in self.native_price_ticks}
            ticks.update({c["symbol"]: c["price_tick"] for c in contracts if c.get("price_tick")})
            self.native_price_ticks = ticks
            self.native_symbols = eligible
            self.native_quote_symbols = eligible | held
            self.contracts = contracts
        else:
            self.contracts = snapshot["contracts"]
        self.last_market_refresh = time.monotonic()

        logger.info(
            "Market refreshed | contracts=%s | priced=%s",
            snapshot["crypto_usdt_contracts"],
            snapshot["priced_contracts"],
        )

    async def update_one(self, symbol, interval, server_time):
        key = (symbol, interval)
        if key in self.inflight_updates:
            return None
        self.inflight_updates.add(key)
        try:
            return await self._update_one_impl(symbol, interval, server_time)
        finally:
            self.inflight_updates.discard(key)

    async def _update_one_impl(self, symbol, interval, server_time):
        key = (symbol, interval)

        if self.retry_after.get(key, 0) > time.monotonic():
            return None

        semaphore = self.minute_semaphore if interval == "1m" else self.semaphore
        async with semaphore:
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
        queues = await asyncio.to_thread(self.build_bulk_queue, server_time) if NATIVE else self.build_bulk_queue(server_time)
        tasks = self.select_bulk_tasks(queues)

        if not tasks:
            return

        logger.info(
            "Bulk batch started | requests=%s",
            len(tasks),
        )

        started = time.perf_counter()
        results = []
        batch_size = CONCURRENCY if NATIVE else len(tasks)
        for offset in range(0,len(tasks),batch_size):
            results.extend(await asyncio.gather(*(
                self.update_one(symbol,interval,server_time)
                for symbol,interval in tasks[offset:offset+batch_size])))
            if NATIVE:
                await asyncio.sleep(0)

        self.performance_samples['bulk_ms'].append((time.perf_counter()-started)*1000)
        successful = sum(
            result is not None for result in results
        )

        logger.info(
            "Bulk batch completed | successful=%s/%s",
            successful,
            len(tasks),
        )


    async def native_priority_15m(self, server_time):
        """Refresh held/armed markets ahead of the large universe batch."""
        from app.trading.native_setups import confirm_hourly
        from app.trading.native_execution import trail_active
        started = time.perf_counter()
        symbols = await asyncio.to_thread(get_waiting_symbols)
        stale = await asyncio.to_thread(get_stale_symbols, "15m", symbols,
                                         server_time, dict(self.retry_after), time.monotonic())
        if stale:
            await asyncio.gather(*(self.update_one(symbol,"15m",server_time) for symbol in stale))
        await asyncio.to_thread(confirm_hourly, server_time)
        await asyncio.to_thread(trail_active, server_time)
        self.performance_samples["priority_15m_ms"].append((time.perf_counter()-started)*1000)

    async def evaluate_due_symbols(self, server_time):
        symbols = [item["symbol"] for item in self.contracts]
        active_symbols = set(symbols)
        self.evaluation_attempted = {
            symbol: source for symbol, source in self.evaluation_attempted.items()
            if symbol in active_symbols
        }
        due = await asyncio.to_thread(get_due_evaluation_symbols, symbols,
            attempted=dict(self.evaluation_attempted), server_time=server_time)

        if not due:
            return
        if NATIVE:
            priority=set(await asyncio.to_thread(get_waiting_symbols))
            priority.add("BTC-SWAP-USDT")
            due.sort(key=lambda pair: pair[0] not in priority)

        logger.info(
            "Market evaluation started | due_symbols=%s",
            len(due),
        )

        if NATIVE and self.evaluation_pool is None:
            # Two-vCPU host: reserve one independent process for scoring.
            self.evaluation_pool=ProcessPoolExecutor(max_workers=1,mp_context=multiprocessing.get_context('spawn'))
        errors_before=self.evaluation_process_errors
        semaphore = asyncio.Semaphore(2 if NATIVE else EVALUATION_CONCURRENCY)

        async def evaluate_one(symbol, source_timestamp):
            async with semaphore:
                try:
                    if NATIVE:
                        from app.core import database
                        result=cached_evaluation(symbol,source_timestamp)
                        if result is None:
                            started=time.perf_counter()
                            try:
                                computed=await asyncio.get_running_loop().run_in_executor(
                                    self.evaluation_pool,compute_evaluation,symbol,source_timestamp,str(database.DB_PATH))
                                self.evaluation_process_jobs+=1
                                result=publish_evaluation(symbol,source_timestamp,computed)
                                self.performance_samples['evaluation_worker_ms'].append((time.perf_counter()-started)*1000)
                            except BrokenProcessPool:
                                self.evaluation_process_errors+=1
                                # Retry on next cycle; never publish an invented score.
                                return "ERROR"
                    else:
                        result = await asyncio.to_thread(
                            get_evaluation_for_source, symbol, source_timestamp
                        )
                    if result is None:
                        return "SKIPPED"
                    self.evaluation_attempted[symbol] = source_timestamp
                    return "EVALUATED"

                except Exception:
                    logger.exception(
                        "Market evaluation failed | %s", symbol
                    )
                    return "ERROR"

        started = time.perf_counter()
        results = await asyncio.gather(*[
            evaluate_one(symbol, timestamp)
            for symbol, timestamp in due
        ])

        self.performance_samples["evaluation_ms"].append((time.perf_counter()-started)*1000)
        if NATIVE and self.evaluation_pool is not None and self.evaluation_process_errors>errors_before:
            pool,self.evaluation_pool=self.evaluation_pool,None
            await asyncio.to_thread(pool.shutdown,wait=True,cancel_futures=True)
        evaluated = results.count("EVALUATED")
        logger.info(
            "Market evaluation completed | evaluated=%s | skipped=%s | errors=%s",
            evaluated,
            len(results) - evaluated - results.count("ERROR"),
            results.count("ERROR"),
        )

    async def advance_minutes(self, server_time):
        from app.trading.v093_service import process_new_1m_candles

        if self.ready_5m_bucket != server_time // INTERVAL_MS["5m"]:
            return
        async with self.minute_lock:
            blocked = (self.v093_gap_repair_status["failed_1m_symbols"]
                       | self.v093_gap_repair_status["missing_1m_cursor_symbols"])
            receipts = {key: receipt for key, receipt in self.minute_receipts.items()
                        if key[0] not in blocked and key[1] + INTERVAL_MS["1m"] <= server_time}
            decisions = dict.fromkeys(receipts)
            execution_books = dict(self.execution_books)
            def process_and_time_commit():
                process_new_1m_candles((), server_time, blocked_symbols=blocked,
                                       decision_times=decisions, execution_books=execution_books)
                return time.time_ns() // 1_000_000

            committed_ms = await asyncio.to_thread(process_and_time_commit)
            for (symbol, stamp), decision_ms in decisions.items():
                if decision_ms is None:
                    continue
                receipt = self.minute_receipts.pop((symbol, stamp))
                execution_log.info("minute_latency symbol=%s close_ms=%d receipt_ms=%d "
                                   "decision_ms=%d commit_ms=%d", symbol,
                                   stamp + INTERVAL_MS["1m"], receipt, decision_ms, committed_ms)

    async def live_minute_loop(self):
        """Fetch required authoritative 1m closes independently of bulk analysis."""
        duration = INTERVAL_MS["1m"]
        finished_bucket = None
        last_bucket = None
        completed = set()
        while self.running:
            try:
                local_ms = time.time_ns() // 1_000_000
                if self.ready_5m_bucket is None or local_ms // duration <= (finished_bucket or 0):
                    await asyncio.sleep(min(0.5, (duration - local_ms % duration) / 1000))
                    continue
                server = await self.api.server_time()
                server_time = int(server["serverTime"])
                current_bucket = server_time // duration
                if current_bucket != last_bucket:
                    last_bucket = current_bucket
                    completed.clear()
                    self.minute_receipts = {
                        key: value for key, value in self.minute_receipts.items()
                        if key[1] >= (current_bucket - 2) * duration
                    }
                symbols = await asyncio.to_thread(get_waiting_symbols)
                expected = (current_bucket - 1) * duration
                pending = set(symbols) - completed
                async def fetch(symbol):
                    result = await self.update_one(symbol, "1m", server_time)
                    if not result or (result["last_timestamp"] or 0) < expected:
                        return
                    completed.add(symbol)
                    if result["inserted"] and result["latest_receipt_ms"] is not None:
                        self.minute_receipts[symbol, expected] = result["latest_receipt_ms"]
                        return True
                    return False

                tasks = [asyncio.create_task(fetch(symbol)) for symbol in pending]
                try:
                    for done in asyncio.as_completed(tasks):
                        if await done:
                            await self.advance_minutes(server_time)
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                if set(symbols) <= completed:
                    finished_bucket = current_bucket
            except Exception:
                logger.exception("Closed-minute processing failed")
            await asyncio.sleep(0.25)

    async def repair_v093_gaps(self, server_time):
        """Backfill strategy history and report symbols that must not advance."""
        now = time.monotonic()
        if now - self.last_v093_gap_repair < 60:
            return {
                key: set(value)
                for key, value in self.v093_gap_repair_status.items()
            }
        # Mark the repair as in-progress. If any unexpected exception escapes,
        # the next strategy cycle must retry immediately instead of trusting
        # a stale cached status for another 60 seconds.
        self.last_v093_gap_repair = float("-inf")

        duration_by_interval = {
            "1m": INTERVAL_MS["1m"],
            "5m": INTERVAL_MS["5m"],
        }

        with get_db() as db:
            m5_rows = db.execute(
                "SELECT symbol,last_timestamp FROM v093_runtime_cursor WHERE interval='5m'"
            ).fetchall()

            setup_rows = db.execute("""
                SELECT symbol,created_at_ms,last_5m_processed_ms
                FROM ob_setups
                WHERE status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')
            """).fetchall()

            active_symbols = [
                r[0] for r in db.execute("""
                    SELECT symbol FROM ob_setups
                    WHERE status='WAITING_1M_RETEST'
                    UNION
                    SELECT symbol FROM v093_trades
                    WHERE status='ACTIVE'
                """).fetchall()
            ]

        tasks = {}
        missing_1m_cursor_symbols = set()

        def add_range(symbol, interval, cursor):
            duration = duration_by_interval[interval]
            latest_closed = (
                (int(server_time) // duration) * duration
            ) - duration

            start = int(cursor) + duration
            # The live minute runner owns the newest authoritative close.
            # Repair fills earlier holes so both paths do not race to save it.
            end_exclusive = latest_closed if interval == "1m" else latest_closed + duration

            if start >= end_exclusive:
                return

            key = (symbol, interval)
            existing = tasks.get(key)
            if existing:
                tasks[key] = (
                    min(existing[0], start),
                    max(existing[1], end_exclusive),
                )
            else:
                tasks[key] = (start, end_exclusive)

        # Scanner 5m cursors.
        for row in m5_rows:
            add_range(row["symbol"], "5m", int(row["last_timestamp"]))

        # Independent 5m cursors for pending setups.
        for row in setup_rows:
            cursor = row["last_5m_processed_ms"]
            if cursor is None:
                cursor = int(row["created_at_ms"]) - duration_by_interval["5m"]
            add_range(row["symbol"], "5m", int(cursor))

        # The 1m cursor is shared by pending retests and active trades.
        # Never invent a cursor when one is missing: that could skip trade history.
        from app.trading.v093_service import _runtime_cursor
        for symbol in set(active_symbols):
            cursor = _runtime_cursor(symbol, "1m")
            if cursor is None:
                missing_1m_cursor_symbols.add(symbol)
                logger.error(
                    "v0.93 1m repair blocked: missing runtime cursor | %s",
                    symbol,
                )
                continue
            add_range(symbol, "1m", cursor)

        semaphore = asyncio.Semaphore(8)

        async def repair(item):
            (symbol, interval), (start, end_exclusive) = item
            async with semaphore:
                try:
                    return await backfill_candle_range(
                        symbol, interval, start, end_exclusive,
                        self.api, server_time,
                    )
                except Exception:
                    logger.exception(
                        "v0.93 gap repair failed | %s | %s",
                        symbol, interval,
                    )
                    return False

        items = []
        with get_db() as db:
            for (symbol, interval), (start, end) in tasks.items():
                duration = duration_by_interval[interval]
                have = db.execute("""
                    SELECT COUNT(*) FROM candles
                    WHERE symbol=? AND interval=? AND timestamp>=? AND timestamp<?
                        AND (timestamp - ?) % ? = 0
                """, (symbol, interval, start, end, start, duration)).fetchone()[0]
                if have != (end - start) // duration:
                    items.append(((symbol, interval), (start, end)))
        results = await asyncio.gather(*[
            repair(item) for item in items
        ])

        failed_5m_symbols = set()
        failed_1m_symbols = set()
        for ((symbol, interval), _), success in zip(items, results):
            if not success:
                if interval == "5m":
                    failed_5m_symbols.add(symbol)
                elif interval == "1m":
                    failed_1m_symbols.add(symbol)

        self.v093_gap_repair_status = {
            "failed_5m_symbols": failed_5m_symbols,
            "failed_1m_symbols": failed_1m_symbols,
            "missing_1m_cursor_symbols": missing_1m_cursor_symbols,
        }
        # Start the 60-second throttle only after a complete repair pass.
        self.last_v093_gap_repair = now

        logger.info(
            "v0.93 gap repair | ranges=%s | complete=%s | failed_5m=%s | "
            "failed_1m=%s | missing_1m_cursor=%s",
            len(tasks),
            sum(bool(x) for x in results),
            sorted(failed_5m_symbols),
            sorted(failed_1m_symbols),
            sorted(missing_1m_cursor_symbols),
        )

        return {
            key: set(value)
            for key, value in self.v093_gap_repair_status.items()
        }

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

    async def prepare_live_rollover(self, server_time):
        """Advance existing setups before the full-universe scan on a clean rollover."""
        from app.trading.paper_risk import BTC_SYMBOL, INTERVALS
        from app.trading.v093_service import process_new_5m_candles

        duration = INTERVAL_MS["5m"]
        bucket = server_time // duration
        if self.ready_5m_bucket != bucket - 1:
            return

        all_symbols = [item["symbol"] for item in self.contracts]
        closed_open = (bucket - 1) * duration
        with get_db() as db:
            catching_up = db.execute("""
                SELECT 1 FROM json_each(?) symbols
                LEFT JOIN v093_runtime_cursor cursor
                  ON cursor.symbol=symbols.value AND cursor.interval='5m'
                WHERE cursor.last_timestamp IS NULL OR cursor.last_timestamp < ?
                LIMIT 1
            """, (json.dumps(all_symbols), closed_open - duration)).fetchone()
            waiting = db.execute("""
                SELECT symbol, MIN(COALESCE(last_5m_processed_ms, created_at_ms - ?)) AS cursor
                FROM ob_setups
                WHERE status IN ('WAITING_5M_CONFIRMATION', 'WAITING_1M_RETEST')
                GROUP BY symbol
            """, (duration,)).fetchall()

        # An older scanner candle can create a setup that also confirms in
        # this batch. Keep the original scanner-first order on catch-up.
        if catching_up:
            return

        required = {interval: [BTC_SYMBOL] for interval in INTERVALS}
        required["5m"].extend(row["symbol"] for row in waiting if row["symbol"] != BTC_SYMBOL)
        requests = [(symbol, interval) for interval, symbols in required.items()
                    for symbol in get_stale_symbols(interval, symbols, server_time, {}, 0)]
        await asyncio.gather(*(self.update_one(symbol, interval, server_time)
                               for symbol, interval in requests))
        if any(get_stale_symbols(interval, symbols, server_time, {}, 0)
               for interval, symbols in required.items()):
            return

        # A newly scanned setup starts with its cursor on the newly closed
        # 5m bar and cannot confirm on that bar. Existing setups still need
        # all their predecessor candles, and BTC admission data must be ready.
        with get_db() as db:
            for row in waiting:
                start = int(row["cursor"]) + duration
                if start > closed_open:
                    continue
                have = db.execute("""
                    SELECT COUNT(*) FROM candles
                    WHERE symbol=? AND interval='5m' AND timestamp BETWEEN ? AND ?
                        AND (timestamp - ?) % ? = 0
                """, (row["symbol"], start, closed_open, start, duration)).fetchone()[0]
                if have != (closed_open - start) // duration + 1:
                    return

        await asyncio.to_thread(process_new_5m_candles, all_symbols, server_time)
        self.ready_5m_bucket = bucket
        await self.advance_minutes(server_time)

    async def run_cycle(self):
        server = await self.api.server_time()
        server_time = int(server["serverTime"])

        if (
            not self.contracts
            or time.monotonic() - self.last_market_refresh
            >= MARKET_REFRESH_SECONDS
        ):
            await self.fetch_market(server_time)
            if self.ws_task is None or self.ws_task.done():
                self.ws_client = ToobitMarketWebSocket(lambda: [x["symbol"] for x in self.contracts], self._on_ws_message, self._on_ws_connection)
                self.ws_task = asyncio.create_task(self.ws_client.run_forever())

        if NATIVE:
            from app.trading.native_setups import scan_hourly, confirm_hourly
            if time.monotonic()-self.last_priority_check>=1:
                self.last_priority_check=time.monotonic()
                await self.native_priority_15m(server_time)
            if self.bulk_task is None or self.bulk_task.done():
                if self.bulk_task is not None:
                    self.bulk_task.result()
                self.bulk_server_time = server_time
                self.bulk_task = asyncio.create_task(self.native_bulk_cycle(server_time))
            return
        await self.prepare_live_rollover(server_time)
        await self.update_bulk_data(server_time)

        # Strategy work runs on a short cadence rather than every data-engine
        # loop; market refresh remains unchanged. Startup history is context,
        # never a strategy replay.
        if (self.ready_5m_bucket != server_time // INTERVAL_MS["5m"]
                or time.monotonic() - self.last_v093_strategy_cycle >= 5.0):
            self.last_v093_strategy_cycle = time.monotonic()
            from app.trading.v093_service import (
                initialize_live_cursors, process_new_5m_bos,
                process_new_5m_candles,
                expire_unactivated_setups, record_equity_snapshot,
            )
            # Scan every eligible Toobit Crypto USDT-SWAP contract. Watchlist is not
            # an eligibility gate for strategy setup creation.
            all_symbols = [item["symbol"] for item in self.contracts]
            await asyncio.to_thread(initialize_live_cursors, all_symbols, server_time)
            repair_status = await self.repair_v093_gaps(server_time)

            blocked_5m = repair_status["failed_5m_symbols"]

            await asyncio.to_thread(expire_unactivated_setups, server_time)
            await self.evaluate_due_symbols(server_time)

            # A failed 5m repair blocks scanner and setup confirmation only
            # for the affected symbols. Healthy symbols continue normally.
            await asyncio.to_thread(
                process_new_5m_bos,
                [s for s in all_symbols if s not in blocked_5m],
                server_time,
            )
            await asyncio.to_thread(
                process_new_5m_candles,
                all_symbols, server_time, blocked_symbols=blocked_5m
            )

            # Preserve the 5m-before-1m ordering at shared boundaries.
            self.ready_5m_bucket = server_time // INTERVAL_MS["5m"]
            await self.advance_minutes(server_time)
            await asyncio.to_thread(record_equity_snapshot, server_time)

    async def native_bulk_cycle(self, server_time):
        from app.trading.native_setups import scan_hourly, confirm_hourly
        from app.trading.native_execution import trail_active
        await self.update_bulk_data(server_time)
        if time.monotonic()-self.last_v093_strategy_cycle>=5:
            self.last_v093_strategy_cycle=time.monotonic()
            await self.evaluate_due_symbols(server_time)
            symbols=[item["symbol"] for item in self.contracts]
            await asyncio.to_thread(scan_hourly,symbols,server_time,self.native_boot_ms)
            await asyncio.to_thread(confirm_hourly,server_time)
            await asyncio.to_thread(trail_active,server_time)

    async def run_forever(self):
        self.running = True
        self.flush_task = asyncio.create_task(self.flush_quotes())
        if NATIVE:
            from app.trading import dynamic
            if dynamic.enabled():
                self.dynamic_task = asyncio.create_task(dynamic.monitor(self))
            self.execution_task = asyncio.create_task(self.native_execution_worker())
            from app.market.book_checks import monitor
            self.check_task = asyncio.create_task(monitor(self, verification_symbols))
            self.lag_task = asyncio.create_task(self.monitor_loop_lag())
            self.equity_task = asyncio.create_task(self.native_equity_loop())
        else:
            self.minute_task = asyncio.create_task(self.live_minute_loop())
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
