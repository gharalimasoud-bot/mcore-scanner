import asyncio
import logging
import time

from app.core.database import get_db
from app.market.candles import INTERVAL_MS, parse_candle
from app.exchange.toobit import ToobitClient


logger = logging.getLogger("mcore.candle_cache")


def get_last_timestamp(symbol: str, interval: str):
    with get_db() as db:
        row = db.execute(
            """
            SELECT MAX(timestamp)
            FROM candles
            WHERE symbol = ? AND interval = ?
            """,
            (symbol, interval),
        ).fetchone()

    return row[0] if row and row[0] is not None else None


def save_candles(symbol: str, interval: str, candles):
    if not candles:
        return 0

    rows = [
        (
            symbol, interval, c.timestamp,
            c.open, c.high, c.low, c.close,
            c.volume, c.quote_volume, c.trades,
        )
        for c in candles
    ]

    with get_db() as db:
        before = db.total_changes

        db.executemany(
            """
            INSERT OR IGNORE INTO candles (
                symbol, interval, timestamp,
                open, high, low, close,
                volume, quote_volume, trades
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

        return db.total_changes - before


async def update_candle_cache(
    symbol: str,
    interval: str,
    initial_limit: int = 200,
    api: ToobitClient | None = None,
    server_time: int | None = None,
    initial_start_time: int | None = None,
):
    if interval not in INTERVAL_MS:
        raise ValueError(f"Unsupported interval: {interval}")

    duration = INTERVAL_MS[interval]
    last_timestamp = await asyncio.to_thread(get_last_timestamp,symbol,interval)

    owns_api = api is None

    if owns_api:
        api = ToobitClient()

    total_received = 0
    total_inserted = 0
    pages = 0
    latest_receipt_ms = None

    try:
        if server_time is None:
            server = await api.server_time()
            server_time = int(server["serverTime"])

        if last_timestamp is None:
            if initial_start_time is None:
                raw = await api.klines(
                    symbol,
                    interval=interval,
                    limit=min(initial_limit + 2, 1000),
                    end_time=server_time,
                )
                received_ms = time.time_ns() // 1_000_000

                pages = 1

                closed = [
                    parse_candle(row)
                    for row in raw
                    if int(row[0]) + duration <= server_time
                ]

                closed.sort(key=lambda c: c.timestamp)
                closed = closed[-initial_limit:]

                total_received += len(closed)
                latest_receipt_ms = received_ms
                total_inserted += await asyncio.to_thread(save_candles, symbol, interval, closed)

            else:
                # Backfill from the predecessor candle needed by replay.
                cursor = max(
                    0,
                    (int(initial_start_time) // duration) * duration,
                )

                while cursor + duration <= server_time:
                    raw = await api.klines(
                        symbol,
                        interval=interval,
                        limit=1000,
                        start_time=cursor,
                        end_time=server_time,
                    )
                    received_ms = time.time_ns() // 1_000_000

                    pages += 1

                    if not raw:
                        break

                    raw.sort(key=lambda row: int(row[0]))

                    closed = [
                        parse_candle(row)
                        for row in raw
                        if int(row[0]) >= cursor
                        and int(row[0]) + duration <= server_time
                    ]

                    if not closed:
                        break

                    total_received += len(closed)
                    latest_receipt_ms = received_ms
                    total_inserted += await asyncio.to_thread(save_candles, symbol, interval, closed)

                    last_closed_timestamp = max(
                        candle.timestamp for candle in closed
                    )
                    next_cursor = last_closed_timestamp + duration

                    if next_cursor <= cursor:
                        raise RuntimeError(
                            f"Initial pagination did not advance: {symbol} {interval}"
                        )

                    cursor = next_cursor

                    if len(raw) < 1000:
                        break

                    if pages >= 1000:
                        raise RuntimeError(
                            f"Initial pagination safety limit reached: {symbol} {interval}"
                        )

        else:
            cursor = last_timestamp + duration

            while cursor + duration <= server_time:
                raw = await api.klines(
                    symbol,
                    interval=interval,
                    limit=1000,
                    start_time=cursor,
                    end_time=server_time,
                )
                received_ms = time.time_ns() // 1_000_000

                pages += 1

                if not raw:
                    break

                raw.sort(key=lambda row: int(row[0]))

                closed = [
                    parse_candle(row)
                    for row in raw
                    if int(row[0]) >= cursor
                    and int(row[0]) + duration <= server_time
                ]

                if not closed:
                    break

                total_received += len(closed)
                latest_receipt_ms = received_ms
                total_inserted += await asyncio.to_thread(save_candles, symbol, interval, closed)

                last_closed_timestamp = max(
                    c.timestamp for c in closed
                )

                next_cursor = last_closed_timestamp + duration

                if next_cursor <= cursor:
                    raise RuntimeError(
                        f"Pagination did not advance: {symbol} {interval}"
                    )

                cursor = next_cursor

                if len(raw) < 1000:
                    break

                if pages >= 1000:
                    raise RuntimeError(
                        f"Pagination safety limit reached: {symbol} {interval}"
                    )

        return {
            "symbol": symbol,
            "interval": interval,
            "pages": pages,
            "received": total_received,
            "inserted": total_inserted,
            "last_timestamp": await asyncio.to_thread(get_last_timestamp,symbol,interval),
            "latest_receipt_ms": latest_receipt_ms,
        }

    finally:
        if owns_api:
            await api.close()


async def backfill_candle_range(
    symbol: str,
    interval: str,
    start_time: int,
    end_time_exclusive: int,
    api,
    server_time: int,
) -> bool:
    """Fetch and persist a complete, contiguous historical candle range."""
    duration = INTERVAL_MS[interval]
    cursor = (int(start_time) // duration) * duration
    end_time_exclusive = int(end_time_exclusive)

    if cursor >= end_time_exclusive:
        return True

    expected = list(range(cursor, end_time_exclusive, duration))
    received = {}

    while cursor < end_time_exclusive:
        raw = await api.klines(
            symbol,
            interval=interval,
            limit=1000,
            start_time=cursor,
            end_time=end_time_exclusive - 1,
        )

        if not raw:
            break

        raw.sort(key=lambda row: int(row[0]))
        closed = [
            parse_candle(row)
            for row in raw
            if int(row[0]) >= cursor
            and int(row[0]) < end_time_exclusive
            and int(row[0]) + duration <= server_time
        ]

        if not closed:
            break

        for candle in closed:
            received[candle.timestamp] = candle

        last_timestamp = max(received)
        next_cursor = last_timestamp + duration

        if next_cursor <= cursor:
            raise RuntimeError(
                f"Gap repair pagination did not advance: {symbol} {interval}"
            )

        cursor = next_cursor

        if len(raw) < 1000 and cursor < end_time_exclusive:
            break

    missing = [ts for ts in expected if ts not in received]

    if missing:
        logger.warning(
            "Gap repair incomplete | %s | %s | missing=%s",
            symbol, interval, missing[:10],
        )
        return False

    save_candles(
        symbol,
        interval,
        [received[ts] for ts in expected],
    )

    return True
