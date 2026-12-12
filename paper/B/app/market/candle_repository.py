from app.core.database import get_db
from app.market.candles import Candle, INTERVAL_MS


def load_closed_candles(
    symbol: str,
    interval: str,
    server_time: int,
    limit: int = 200,
) -> list[Candle]:
    if interval not in INTERVAL_MS:
        raise ValueError(f"Unsupported interval: {interval}")

    if not symbol or not isinstance(symbol, str):
        raise ValueError("Invalid symbol")

    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be a positive integer")

    if not isinstance(server_time, int) or server_time <= 0:
        raise ValueError("server_time must be a positive integer")

    duration = INTERVAL_MS[interval]
    latest_closed_timestamp = ((server_time // duration) * duration) - duration

    with get_db() as db:
        rows = db.execute(
            """
            SELECT timestamp, open, high, low, close,
                   volume, quote_volume, trades
            FROM candles
            WHERE symbol = ?
              AND interval = ?
              AND timestamp <= ?
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (symbol, interval, latest_closed_timestamp, limit),
        ).fetchall()

    rows.reverse()

    return [
        Candle(
            timestamp=row["timestamp"],
            open=row["open"],
            high=row["high"],
            low=row["low"],
            close=row["close"],
            volume=row["volume"],
            quote_volume=row["quote_volume"],
            trades=row["trades"],
        )
        for row in rows
    ]



def load_closed_candles_after(
    symbol: str,
    interval: str,
    server_time: int,
    after_timestamp: int,
    limit: int = 500,
) -> list[Candle]:
    if interval not in INTERVAL_MS:
        raise ValueError(f"Unsupported interval: {interval}")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        raise ValueError("limit must be a positive integer")

    duration = INTERVAL_MS[interval]
    latest_closed_timestamp = ((server_time // duration) * duration) - duration

    with get_db() as db:
        rows = db.execute(
            """
            SELECT timestamp, open, high, low, close,
                   volume, quote_volume, trades
            FROM candles
            WHERE symbol = ?
              AND interval = ?
              AND timestamp > ?
              AND timestamp <= ?
            ORDER BY timestamp ASC
            LIMIT ?
            """,
            (symbol, interval, after_timestamp, latest_closed_timestamp, limit),
        ).fetchall()

    return [
        Candle(
            timestamp=row["timestamp"],
            open=row["open"],
            high=row["high"],
            low=row["low"],
            close=row["close"],
            volume=row["volume"],
            quote_volume=row["quote_volume"],
            trades=row["trades"],
        )
        for row in rows
    ]


def latest_closed_timestamps(db, symbols, interval, latest_closed):
    requested = ",".join("(?)" for _ in symbols)
    return db.execute(f"""
        WITH requested(symbol) AS (VALUES {requested})
        SELECT r.symbol, (
            SELECT c.timestamp FROM candles c
            WHERE c.symbol=r.symbol AND c.interval=? AND c.timestamp<=?
            ORDER BY c.timestamp DESC LIMIT 1
        ) AS ts FROM requested r
        ORDER BY r.symbol
    """, [*symbols, interval, latest_closed]).fetchall()
