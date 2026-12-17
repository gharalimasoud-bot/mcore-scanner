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


def load_closed_bundle(requests, server_time, limit=200):
    """Read several exact closed series using one consistent SQLite snapshot."""
    if not isinstance(server_time,int) or server_time<=0:
        raise ValueError("Invalid server_time")
    if not isinstance(limit,int) or isinstance(limit,bool) or limit<=0:
        raise ValueError("Invalid limit")
    result={}
    with get_db() as db:
        db.execute("BEGIN")
        for symbol,interval in dict.fromkeys(requests):
            if interval not in INTERVAL_MS or not isinstance(symbol,str) or not symbol:
                raise ValueError("Invalid candle request")
            duration=INTERVAL_MS[interval]
            cutoff=server_time//duration*duration-duration
            rows=db.execute("""SELECT timestamp,open,high,low,close,volume,quote_volume,trades
                FROM candles WHERE symbol=? AND interval=? AND timestamp<=?
                ORDER BY timestamp DESC LIMIT ?""",(symbol,interval,cutoff,limit)).fetchall()
            result[symbol,interval]=[Candle(*row) for row in reversed(rows)]
    return result
