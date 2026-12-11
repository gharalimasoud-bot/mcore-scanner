import numpy as np

from app.strategy.indicators import atr, swing_points


def analyze_liquidity(
    highs,
    lows,
    closes,
    atr_period=14,
    swing_left=3,
    swing_right=3,
    equal_atr_tolerance=0.10,
):
    highs = np.asarray(highs, dtype=np.float64)
    lows = np.asarray(lows, dtype=np.float64)
    closes = np.asarray(closes, dtype=np.float64)

    if not (highs.ndim == lows.ndim == closes.ndim == 1):
        raise ValueError("Inputs must be one-dimensional")

    if not (len(highs) == len(lows) == len(closes)):
        raise ValueError("Unequal input lengths")

    if len(closes) < max(atr_period + 1, swing_left + swing_right + 3):
        raise ValueError("Insufficient candles")

    if not all(np.all(np.isfinite(x)) for x in (highs, lows, closes)):
        raise ValueError("Non-finite market data")

    if np.any(highs < lows):
        raise ValueError("Invalid high/low")

    if np.any(highs < closes) or np.any(lows > closes):
        raise ValueError("Close outside high/low")

    if (
        not isinstance(equal_atr_tolerance, (int, float))
        or isinstance(equal_atr_tolerance, bool)
        or not np.isfinite(equal_atr_tolerance)
        or equal_atr_tolerance <= 0
    ):
        raise ValueError("Invalid equal ATR tolerance")

    atr_values = atr(highs, lows, closes, atr_period)

    swing_high, swing_low = swing_points(
        highs, lows, swing_left, swing_right
    )

    high_levels = []
    low_levels = []
    sweeps = []
    equal_highs = []
    equal_lows = []

    for i in range(len(closes)):
        pivot_index = i - swing_right

        # A pivot is usable only after right-side confirmation.
        if pivot_index >= swing_left and np.isfinite(atr_values[i]):
            tolerance = float(atr_values[i] * equal_atr_tolerance)

            if swing_high[pivot_index]:
                price = float(highs[pivot_index])

                matching = [
                    level for level in high_levels
                    if not level["swept"]
                    and abs(level["price"] - price) <= tolerance
                ]

                if matching:
                    level = min(
                        matching,
                        key=lambda x: abs(x["price"] - price)
                    )
                    level["touches"].append({
                        "index": pivot_index,
                        "confirmed_at": i,
                        "price": price,
                    })
                    level["price"] = float(
                        np.mean([x["price"] for x in level["touches"]])
                    )
                    level["updated_at"] = i

                    if len(level["touches"]) == 2:
                        equal_highs.append({
                            "price": level["price"],
                            "pivot_indices": [
                                x["index"] for x in level["touches"]
                            ],
                            "confirmed_at": i,
                        })
                else:
                    high_levels.append({
                        "side": "BUY_SIDE",
                        "price": price,
                        "touches": [{
                            "index": pivot_index,
                            "confirmed_at": i,
                            "price": price,
                        }],
                        "created_at": i,
                        "updated_at": i,
                        "swept": False,
                    })

            if swing_low[pivot_index]:
                price = float(lows[pivot_index])

                matching = [
                    level for level in low_levels
                    if not level["swept"]
                    and abs(level["price"] - price) <= tolerance
                ]

                if matching:
                    level = min(
                        matching,
                        key=lambda x: abs(x["price"] - price)
                    )
                    level["touches"].append({
                        "index": pivot_index,
                        "confirmed_at": i,
                        "price": price,
                    })
                    level["price"] = float(
                        np.mean([x["price"] for x in level["touches"]])
                    )
                    level["updated_at"] = i

                    if len(level["touches"]) == 2:
                        equal_lows.append({
                            "price": level["price"],
                            "pivot_indices": [
                                x["index"] for x in level["touches"]
                            ],
                            "confirmed_at": i,
                        })
                else:
                    low_levels.append({
                        "side": "SELL_SIDE",
                        "price": price,
                        "touches": [{
                            "index": pivot_index,
                            "confirmed_at": i,
                            "price": price,
                        }],
                        "created_at": i,
                        "updated_at": i,
                        "swept": False,
                    })

        # A level cannot be swept before its confirmation.
        for level in high_levels:
            if (
                not level["swept"]
                and i > level["updated_at"]
                and highs[i] > level["price"]
                and closes[i] < level["price"]
            ):
                level["swept"] = True
                level["swept_at"] = i

                sweeps.append({
                    "type": "BUY_SIDE_SWEEP",
                    "direction": "BEARISH",
                    "level": level["price"],
                    "index": i,
                    "close": float(closes[i]),
                })

        for level in low_levels:
            if (
                not level["swept"]
                and i > level["updated_at"]
                and lows[i] < level["price"]
                and closes[i] > level["price"]
            ):
                level["swept"] = True
                level["swept_at"] = i

                sweeps.append({
                    "type": "SELL_SIDE_SWEEP",
                    "direction": "BULLISH",
                    "level": level["price"],
                    "index": i,
                    "close": float(closes[i]),
                })

    # Add age to every sweep using closed-candle indices.
    for event in sweeps:
        event["age_candles"] = len(closes) - 1 - event["index"]

    latest_sweeps = []
    last_sweep = None

    if sweeps:
        latest_index = max(event["index"] for event in sweeps)
        latest_sweeps = [
            event for event in sweeps
            if event["index"] == latest_index
        ]

        latest_directions = {
            event["direction"] for event in latest_sweeps
        }

        if len(latest_directions) > 1:
            last_sweep = {
                "type": "AMBIGUOUS_SWEEP",
                "direction": None,
                "index": latest_index,
                "age_candles": len(closes) - 1 - latest_index,
                "events": latest_sweeps,
            }
        else:
            last_sweep = latest_sweeps[-1]

    return {
        "buy_side_liquidity": high_levels,
        "sell_side_liquidity": low_levels,
        "equal_highs": equal_highs,
        "equal_lows": equal_lows,
        "sweeps": sweeps,
        "latest_sweeps": latest_sweeps,
        "last_sweep": last_sweep,
    }
