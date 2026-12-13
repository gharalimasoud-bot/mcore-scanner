import math
import numpy as np

from app.market.candles import INTERVAL_MS
from app.strategy.indicators import sma


BTC_SYMBOL = "BTC-SWAP-USDT"
BTC_INTERVALS = ("1h", "4h")


def analyze_btc_bias(candles_by_interval):
    if not isinstance(candles_by_interval, dict):
        raise ValueError("candles_by_interval must be a dictionary")

    missing = set(BTC_INTERVALS) - set(candles_by_interval)
    if missing:
        raise ValueError(f"Missing intervals: {sorted(missing)}")

    results = {}

    for interval in BTC_INTERVALS:
        candles = candles_by_interval[interval]

        if candles is None or len(candles) < 50:
            raise ValueError(f"Insufficient candles for {interval}")

        duration = INTERVAL_MS[interval]

        timestamps = []
        closes = []

        previous_timestamp = None

        for candle in candles:
            timestamp = candle.timestamp
            close = candle.close

            if (
                not isinstance(timestamp, int)
                or isinstance(timestamp, bool)
                or timestamp <= 0
            ):
                raise ValueError(f"Invalid timestamp for {interval}")

            if timestamp % duration != 0:
                raise ValueError(f"Non-UTC-aligned candle for {interval}")

            if previous_timestamp is not None and timestamp <= previous_timestamp:
                raise ValueError(f"Unordered candles for {interval}")

            if not math.isfinite(float(close)) or float(close) <= 0:
                raise ValueError(f"Invalid close for {interval}")

            timestamps.append(timestamp)
            closes.append(float(close))
            previous_timestamp = timestamp

        closes = np.asarray(closes, dtype=np.float64)
        sma_values = sma(closes, 50)

        current_close = float(closes[-1])
        current_sma = float(sma_values[-1])

        if not math.isfinite(current_sma) or current_sma <= 0:
            raise ValueError(f"Invalid SMA50 for {interval}")

        if current_close > current_sma:
            direction = "BULLISH"
        elif current_close < current_sma:
            direction = "BEARISH"
        else:
            direction = "NEUTRAL"

        results[interval] = {
            "direction": direction,
            "close": current_close,
            "sma50": current_sma,
            "distance_percent": (
                (current_close / current_sma) - 1
            ) * 100,
            "last_candle_timestamp": timestamps[-1],
            "candles_count": len(candles),
        }

    directions = [
        results[interval]["direction"]
        for interval in BTC_INTERVALS
    ]

    if directions == ["BULLISH", "BULLISH"]:
        bias = "BULLISH"
    elif directions == ["BEARISH", "BEARISH"]:
        bias = "BEARISH"
    else:
        bias = "MIXED"

    return {
        "symbol": BTC_SYMBOL,
        "bias": bias,
        "time_basis": "UTC",
        "intervals": results,
    }
