from dataclasses import dataclass
from app.exchange.toobit import ToobitClient


INTERVAL_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}


@dataclass
class Candle:
    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    quote_volume: float
    trades: int


def parse_candle(row):
    return Candle(
        timestamp=int(row[0]),
        open=float(row[1]),
        high=float(row[2]),
        low=float(row[3]),
        close=float(row[4]),
        volume=float(row[5]),
        quote_volume=float(row[7]),
        trades=int(row[8]),
    )


async def get_closed_candles(
    symbol: str,
    interval: str,
    limit: int = 200,
):
    if interval not in INTERVAL_MS:
        raise ValueError(f"Unsupported interval: {interval}")

    api = ToobitClient()

    try:
        server = await api.server_time()
        server_time = int(server["serverTime"])

        raw = await api.klines(
            symbol,
            interval=interval,
            limit=limit + 2,
        )

        duration = INTERVAL_MS[interval]

        candles = [
            parse_candle(row)
            for row in raw
            if int(row[0]) + duration <= server_time
        ]

        candles.sort(key=lambda c: c.timestamp)

        return candles[-limit:]

    finally:
        await api.close()
