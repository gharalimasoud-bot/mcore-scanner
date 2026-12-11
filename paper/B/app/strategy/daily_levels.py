import math


def calculate_previous_day_levels(candles) -> dict:
    """
    Calculate PDH, PDL and PDM from the latest fully closed
    daily candle supplied by the caller.
    """

    if not isinstance(candles, (list, tuple)) or not candles:
        raise ValueError("candles must be a non-empty list or tuple")

    previous_timestamp = None

    for candle in candles:
        try:
            timestamp = int(candle.timestamp)
            open_price = float(candle.open)
            high = float(candle.high)
            low = float(candle.low)
            close = float(candle.close)
        except (AttributeError, TypeError, ValueError):
            raise ValueError("Invalid candle data")

        values = (open_price, high, low, close)

        if timestamp <= 0 or not all(math.isfinite(v) for v in values):
            raise ValueError("Invalid timestamp or non-finite OHLC")

        if low <= 0 or high < low:
            raise ValueError("Invalid candle high or low")

        if not low <= open_price <= high:
            raise ValueError("Open price outside candle range")

        if not low <= close <= high:
            raise ValueError("Close price outside candle range")

        if previous_timestamp is not None and timestamp <= previous_timestamp:
            raise ValueError("Candles must be strictly chronological")

        previous_timestamp = timestamp

    candle = candles[-1]

    pdh = float(candle.high)
    pdl = float(candle.low)

    return {
        "source_timestamp": int(candle.timestamp),
        "pdh": pdh,
        "pdl": pdl,
        "pdm": (pdh + pdl) / 2,
        "range": pdh - pdl,
    }
