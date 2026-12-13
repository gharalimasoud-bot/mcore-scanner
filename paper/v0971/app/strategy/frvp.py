import math


def calculate_frvp(
    candles,
    bins: int = 100,
    value_area_percent: float = 0.70,
) -> dict:
    """
    Estimate Fixed Range Volume Profile from OHLCV candles.

    Quote volume is distributed uniformly across each candle's
    high-low price range. This is an estimate, not trade-level data.
    """

    if not isinstance(candles, (list, tuple)) or not candles:
        raise ValueError("candles must be a non-empty list or tuple")

    if not isinstance(bins, int) or isinstance(bins, bool) or bins < 2:
        raise ValueError("bins must be an integer >= 2")

    if (
        not isinstance(value_area_percent, (int, float))
        or isinstance(value_area_percent, bool)
        or not math.isfinite(value_area_percent)
        or not 0 < value_area_percent <= 1
    ):
        raise ValueError("value_area_percent must be between 0 and 1")

    normalized = []

    for candle in candles:
        try:
            high = float(candle.high)
            low = float(candle.low)
            quote_volume = float(candle.quote_volume)
        except (AttributeError, TypeError, ValueError):
            raise ValueError("Invalid candle data")

        if not all(math.isfinite(v) for v in (high, low, quote_volume)):
            raise ValueError("Candle values must be finite")

        if low < 0 or high < low or quote_volume < 0:
            raise ValueError("Invalid candle high, low or quote volume")

        normalized.append((low, high, quote_volume))

    range_low = min(c[0] for c in normalized)
    range_high = max(c[1] for c in normalized)
    total_volume = sum(c[2] for c in normalized)

    if total_volume <= 0:
        raise ValueError("Total quote volume must be positive")

    if range_high <= range_low:
        raise ValueError("Price range must be greater than zero")

    step = (range_high - range_low) / bins
    edges = [range_low + i * step for i in range(bins + 1)]
    volumes = [0.0] * bins

    for low, high, quote_volume in normalized:
        if quote_volume == 0:
            continue

        candle_range = high - low

        if candle_range == 0:
            index = int((low - range_low) / step)
            index = max(0, min(bins - 1, index))
            volumes[index] += quote_volume
            continue

        for i in range(bins):
            overlap = max(
                0.0,
                min(high, edges[i + 1]) - max(low, edges[i]),
            )

            if overlap > 0:
                volumes[i] += quote_volume * overlap / candle_range

    distributed_volume = sum(volumes)

    if distributed_volume <= 0:
        raise ValueError("Unable to distribute candle volume")

    poc_index = max(range(bins), key=lambda i: volumes[i])

    target_volume = total_volume * value_area_percent
    left = right = poc_index
    value_area_volume = volumes[poc_index]

    while value_area_volume < target_volume and (
        left > 0 or right < bins - 1
    ):
        left_volume = volumes[left - 1] if left > 0 else -1.0
        right_volume = volumes[right + 1] if right < bins - 1 else -1.0

        if left_volume >= right_volume:
            left -= 1
            value_area_volume += volumes[left]
        else:
            right += 1
            value_area_volume += volumes[right]

    profile_bins = [
        {
            "index": i,
            "low": edges[i],
            "high": edges[i + 1],
            "volume": volumes[i],
            "volume_percent": volumes[i] / distributed_volume * 100,
        }
        for i in range(bins)
    ]

    return {
        "range_low": range_low,
        "range_high": range_high,
        "bin_size": step,
        "total_quote_volume": total_volume,
        "distributed_quote_volume": distributed_volume,
        "poc": {
            "index": poc_index,
            "price": (edges[poc_index] + edges[poc_index + 1]) / 2,
            "volume": volumes[poc_index],
        },
        "vah": edges[right + 1],
        "val": edges[left],
        "value_area_percent": value_area_percent,
        "actual_value_area_percent": (
            value_area_volume / distributed_volume * 100
        ),
        "value_area_volume": value_area_volume,
        "value_area_indices": [left, right],
        "bins": profile_bins,
    }
