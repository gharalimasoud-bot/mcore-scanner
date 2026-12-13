from __future__ import annotations

import math
import numpy as np

from app.strategy.indicators import swing_points


def analyze_premium_discount(
    highs,
    lows,
    closes,
    left=3,
    right=3,
):
    highs = np.asarray(highs, dtype=np.float64)
    lows = np.asarray(lows, dtype=np.float64)
    closes = np.asarray(closes, dtype=np.float64)

    if any(x.ndim != 1 for x in (highs, lows, closes)):
        raise ValueError("Inputs must be 1D arrays")

    if not (len(highs) == len(lows) == len(closes)):
        raise ValueError("Unequal input lengths")

    if not isinstance(left, int) or isinstance(left, bool) or left < 1:
        raise ValueError("Invalid left window")

    if not isinstance(right, int) or isinstance(right, bool) or right < 1:
        raise ValueError("Invalid right window")

    if len(highs) < left + right + 2:
        raise ValueError("Insufficient candle history")

    if not all(
        np.all(np.isfinite(x))
        for x in (highs, lows, closes)
    ):
        raise ValueError("Non-finite OHLC values")

    if (
        np.any(highs <= 0)
        or np.any(lows <= 0)
        or np.any(closes <= 0)
        or np.any(highs < lows)
        or np.any(closes > highs)
        or np.any(closes < lows)
    ):
        raise ValueError("Invalid OHLC values")

    swing_high, swing_low = swing_points(
        highs, lows, left=left, right=right
    )

    high_indices = np.flatnonzero(swing_high)
    low_indices = np.flatnonzero(swing_low)
    current_price = float(closes[-1])

    # Find confirmed swing pairs whose range contains current price.
    candidates = []

    for hi in high_indices:
        for lo in low_indices:
            if hi == lo:
                continue

            range_high = float(highs[hi])
            range_low = float(lows[lo])

            if range_high <= range_low:
                continue

            if range_low <= current_price <= range_high:
                candidates.append((max(hi, lo), min(hi, lo), hi, lo))

    if not candidates:
        return {
            "status": "NO_ACTIVE_RANGE",
            "position": None,
            "current_price": current_price,
        }

    # Prefer the most recently formed confirmed range.
    candidates.sort(reverse=True)
    _, _, high_index, low_index = candidates[0]

    range_high = float(highs[high_index])
    range_low = float(lows[low_index])
    equilibrium = (range_high + range_low) / 2

    position_percent = (
        (current_price - range_low)
        / (range_high - range_low)
    ) * 100

    if math.isclose(position_percent, 50.0, abs_tol=1e-10):
        position = "EQUILIBRIUM"
    elif position_percent > 50:
        position = "PREMIUM"
    else:
        position = "DISCOUNT"

    return {
        "status": "VALID",
        "position": position,
        "current_price": current_price,
        "range_high": range_high,
        "range_low": range_low,
        "equilibrium": equilibrium,
        "position_percent": position_percent,
        "premium_percent": max(0.0, position_percent - 50.0),
        "discount_percent": max(0.0, 50.0 - position_percent),
        "swing_high_index": int(high_index),
        "swing_low_index": int(low_index),
        "swing_high_confirmed": True,
        "swing_low_confirmed": True,
    }
