import numpy as np


def calculate_fixed_range_volume_profile(
    candles,
    lookback=100,
    bins=50,
    value_area_pct=0.70,
):
    if not isinstance(lookback, int) or isinstance(lookback, bool) or lookback < 2:
        raise ValueError("Invalid lookback")

    if not isinstance(bins, int) or isinstance(bins, bool) or bins < 2:
        raise ValueError("Invalid bin count")

    if (
        not isinstance(value_area_pct, (int, float))
        or isinstance(value_area_pct, bool)
        or not np.isfinite(value_area_pct)
        or not 0 < value_area_pct <= 1
    ):
        raise ValueError("Invalid value area percentage")

    if len(candles) < lookback:
        raise ValueError("Insufficient candles")

    selected = candles[-lookback:]

    highs = np.asarray([c.high for c in selected], dtype=np.float64)
    lows = np.asarray([c.low for c in selected], dtype=np.float64)
    volumes = np.asarray(
        [c.quote_volume for c in selected],
        dtype=np.float64,
    )

    if not all(np.all(np.isfinite(x)) for x in (highs, lows, volumes)):
        raise ValueError("Non-finite candle data")

    if np.any(lows <= 0) or np.any(highs < lows):
        raise ValueError("Invalid OHLC data")

    if np.any(volumes < 0):
        raise ValueError("Negative quote volume")

    total_volume = float(np.sum(volumes))

    if not np.isfinite(total_volume) or total_volume <= 0:
        raise ValueError("Total quote volume must be positive")

    min_price = float(np.min(lows))
    max_price = float(np.max(highs))

    if max_price == min_price:
        epsilon = max(abs(min_price) * 1e-8, 1e-8)
        min_price -= epsilon
        max_price += epsilon

    edges = np.linspace(min_price, max_price, bins + 1)
    profile_volume = np.zeros(bins, dtype=np.float64)

    # Approximate each candle's quote volume uniformly across its
    # high-low price range.
    for low, high, volume in zip(lows, highs, volumes):
        if volume == 0:
            continue

        if high == low:
            index = np.searchsorted(edges, low, side="right") - 1
            index = min(max(index, 0), bins - 1)
            profile_volume[index] += volume
            continue

        first = max(
            0,
            np.searchsorted(edges, low, side="right") - 1,
        )
        last = min(
            bins - 1,
            np.searchsorted(edges, high, side="left"),
        )

        for index in range(first, last + 1):
            overlap = max(
                0.0,
                min(high, edges[index + 1])
                - max(low, edges[index]),
            )

            if overlap > 0:
                profile_volume[index] += (
                    volume * overlap / (high - low)
                )

    distributed_volume = float(np.sum(profile_volume))

    if not np.isclose(
        distributed_volume,
        total_volume,
        rtol=1e-8,
        atol=1e-8,
    ):
        raise ArithmeticError("Volume distribution mismatch")

    poc_index = int(np.argmax(profile_volume))

    target_volume = total_volume * float(value_area_pct)
    accumulated = float(profile_volume[poc_index])

    lower_index = poc_index
    upper_index = poc_index

    while accumulated < target_volume:
        has_lower = lower_index > 0
        has_upper = upper_index < bins - 1

        if not has_lower and not has_upper:
            break

        lower_volume = (
            profile_volume[lower_index - 1]
            if has_lower else -1.0
        )
        upper_volume = (
            profile_volume[upper_index + 1]
            if has_upper else -1.0
        )

        # On equal volume, expand toward the lower price bin.
        if lower_volume >= upper_volume and has_lower:
            lower_index -= 1
            accumulated += float(profile_volume[lower_index])
        elif has_upper:
            upper_index += 1
            accumulated += float(profile_volume[upper_index])
        else:
            break

    profile = [
        {
            "low": float(edges[i]),
            "high": float(edges[i + 1]),
            "volume": float(profile_volume[i]),
        }
        for i in range(bins)
    ]

    return {
        "poc": float((edges[poc_index] + edges[poc_index + 1]) / 2),
        "poc_low": float(edges[poc_index]),
        "poc_high": float(edges[poc_index + 1]),
        "vah": float(edges[upper_index + 1]),
        "val": float(edges[lower_index]),
        "total_quote_volume": total_volume,
        "value_area_volume": accumulated,
        "value_area_percent": float(accumulated / total_volume),
        "lookback": lookback,
        "bins": bins,
        "profile": profile,
    }
