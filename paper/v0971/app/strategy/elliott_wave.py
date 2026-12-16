import math

from app.market.candles import INTERVAL_MS
from app.strategy.indicators import swing_points


def _ratio_score(value, low, high):
    center = (low + high) / 2
    half_width = (high - low) / 2

    if half_width <= 0:
        return 0.0

    distance = abs(value - center)
    return max(0.0, 25.0 * (1 - distance / (2 * half_width)))


def evaluate_impulse_candidate(pivots):
    """
    Evaluate six alternating confirmed pivots as a standard
    five-wave impulse.

    Pivot format:
    {"index": int, "type": "HIGH"|"LOW", "price": float,
     "confirmed_at": int}
    """

    if not isinstance(pivots, (list, tuple)) or len(pivots) != 6:
        raise ValueError("Exactly six pivots are required")

    normalized = []

    for pivot in pivots:
        try:
            index = pivot["index"]
            pivot_type = pivot["type"]
            price = float(pivot["price"])
            confirmed_at = pivot["confirmed_at"]
        except (KeyError, TypeError, ValueError):
            raise ValueError("Invalid pivot")

        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or not isinstance(confirmed_at, int)
            or isinstance(confirmed_at, bool)
            or index < 0
            or confirmed_at <= index
            or pivot_type not in ("HIGH", "LOW")
            or not math.isfinite(price)
            or price <= 0
        ):
            raise ValueError("Invalid pivot values")

        normalized.append({
            "index": index,
            "type": pivot_type,
            "price": price,
            "confirmed_at": confirmed_at,
        })

    for a, b in zip(normalized, normalized[1:]):
        if b["index"] <= a["index"]:
            raise ValueError("Pivots must be chronological")
        if b["confirmed_at"] < a["confirmed_at"]:
            raise ValueError("Pivot confirmation order is invalid")
        if a["type"] == b["type"]:
            raise ValueError("Pivots must alternate")

    types = [p["type"] for p in normalized]

    if types == ["LOW", "HIGH", "LOW", "HIGH", "LOW", "HIGH"]:
        direction = "BULLISH"
        p = [x["price"] for x in normalized]

        w1 = p[1] - p[0]
        w2 = p[1] - p[2]
        w3 = p[3] - p[2]
        w4 = p[3] - p[4]
        w5 = p[5] - p[4]

        rules = {
            "wave_2_respects_origin": p[2] > p[0],
            "wave_3_exceeds_wave_1": p[3] > p[1],
            "wave_4_no_overlap": p[4] > p[1],
            "wave_5_exceeds_wave_3": p[5] > p[3],
            "wave_3_not_shortest": w3 > min(w1, w5),
        }

    elif types == ["HIGH", "LOW", "HIGH", "LOW", "HIGH", "LOW"]:
        direction = "BEARISH"
        p = [x["price"] for x in normalized]

        w1 = p[0] - p[1]
        w2 = p[2] - p[1]
        w3 = p[2] - p[3]
        w4 = p[4] - p[3]
        w5 = p[4] - p[5]

        rules = {
            "wave_2_respects_origin": p[2] < p[0],
            "wave_3_exceeds_wave_1": p[3] < p[1],
            "wave_4_no_overlap": p[4] < p[1],
            "wave_5_exceeds_wave_3": p[5] < p[3],
            "wave_3_not_shortest": w3 > min(w1, w5),
        }

    else:
        return {
            "valid": False,
            "direction": None,
            "confidence_score": 0.0,
            "reason": "Invalid pivot sequence",
            "rules": {},
        }

    lengths = (w1, w2, w3, w4, w5)

    if not all(math.isfinite(x) for x in lengths):
        raise ValueError("Non-finite wave length")

    if any(x <= 0 for x in lengths):
        return {
            "valid": False,
            "direction": direction,
            "confidence_score": 0.0,
            "score_breakdown": {},
            "ratios": {},
            "wave_lengths": {
                f"wave_{i + 1}": length
                for i, length in enumerate(lengths)
            },
            "rules": {
                **rules,
                "positive_wave_lengths": False,
            },
            "failed_rules": [
                name for name, passed in rules.items() if not passed
            ] + ["positive_wave_lengths"],
            "reason": "Invalid wave geometry",
            "waves": normalized,
        }

    failed_rules = [name for name, passed in rules.items() if not passed]

    ratios = {
        "wave_2_retracement": w2 / w1,
        "wave_3_extension": w3 / w1,
        "wave_4_retracement": w4 / w3,
        "wave_5_extension": w5 / w1,
    }

    score_breakdown = {
        "wave_2_ratio": _ratio_score(
            ratios["wave_2_retracement"], 0.382, 0.786
        ),
        "wave_3_ratio": _ratio_score(
            ratios["wave_3_extension"], 1.0, 2.618
        ),
        "wave_4_ratio": _ratio_score(
            ratios["wave_4_retracement"], 0.236, 0.5
        ),
        "wave_5_ratio": _ratio_score(
            ratios["wave_5_extension"], 0.5, 1.618
        ),
    }

    confidence = (
        sum(score_breakdown.values())
        if not failed_rules
        else 0.0
    )

    return {
        "valid": not failed_rules,
        "direction": direction,
        "confidence_score": round(confidence, 2),
        "score_breakdown": score_breakdown,
        "ratios": ratios,
        "wave_lengths": {
            f"wave_{i + 1}": length
            for i, length in enumerate(lengths)
        },
        "rules": rules,
        "failed_rules": failed_rules,
        "waves": [
            {
                "wave": i + 1,
                "pivot_type": pivot["type"],
                "price": pivot["price"],
                "pivot_index": pivot["index"],
                "confirmed_at": pivot["confirmed_at"],
            }
            for i, pivot in enumerate(normalized)
        ],
    }


def analyze_elliott_waves(
    candles,
    interval,
    swing_left=3,
    swing_right=3,
    max_pivots=30,
    allow_4h=False,
):
    if interval not in ("15m", "1h") and not (allow_4h and interval == "4h"):
        raise ValueError("Elliott Wave interval must be 15m or 1h (4h requires opt-in)")

    if candles is None or len(candles) < 20:
        raise ValueError("Insufficient candles")

    if not isinstance(max_pivots, int) or max_pivots < 6:
        raise ValueError("max_pivots must be an integer >= 6")

    duration = INTERVAL_MS[interval]
    highs = []
    lows = []
    timestamps = []

    for candle in candles:
        timestamp = candle.timestamp
        high = float(candle.high)
        low = float(candle.low)
        open_price = float(candle.open)
        close = float(candle.close)

        if (
            not isinstance(timestamp, int)
            or isinstance(timestamp, bool)
            or timestamp <= 0
            or timestamp % duration != 0
        ):
            raise ValueError("Invalid UTC candle timestamp")

        if not all(
            math.isfinite(x)
            for x in (high, low, open_price, close)
        ):
            raise ValueError("Non-finite OHLC")

        if (
            low <= 0
            or high < low
            or not low <= open_price <= high
            or not low <= close <= high
        ):
            raise ValueError("Invalid OHLC")

        if timestamps and timestamp <= timestamps[-1]:
            raise ValueError("Candles must be chronological")

        timestamps.append(timestamp)
        highs.append(high)
        lows.append(low)

    swing_high, swing_low = swing_points(
        highs,
        lows,
        left=swing_left,
        right=swing_right,
    )

    pivots = []

    for index in range(len(candles)):
        confirmed_at = index + swing_right

        if confirmed_at >= len(candles):
            continue

        # A candle marked as both a high and low pivot is ambiguous.
        # Exclude it rather than creating two pivots at the same index.
        if bool(swing_low[index]) == bool(swing_high[index]):
            continue

        if swing_low[index]:
            pivots.append({
                "index": index,
                "type": "LOW",
                "price": lows[index],
                "confirmed_at": confirmed_at,
                "timestamp": timestamps[index],
                "confirmed_timestamp": timestamps[confirmed_at],
            })
        else:
            pivots.append({
                "index": index,
                "type": "HIGH",
                "price": highs[index],
                "confirmed_at": confirmed_at,
                "timestamp": timestamps[index],
                "confirmed_timestamp": timestamps[confirmed_at],
            })

    pivots.sort(key=lambda x: x["index"])

    # Collapse consecutive pivots of the same type.
    alternating = []

    for pivot in pivots:
        if not alternating or alternating[-1]["type"] != pivot["type"]:
            alternating.append(pivot)
            continue

        previous = alternating[-1]

        more_extreme = (
            pivot["price"] > previous["price"]
            if pivot["type"] == "HIGH"
            else pivot["price"] < previous["price"]
        )

        if more_extreme:
            alternating[-1] = pivot

    alternating = alternating[-max_pivots:]

    candidates = []

    for start in range(max(0, len(alternating) - 20), len(alternating) - 5):
        window = alternating[start:start + 6]

        if len(window) != 6:
            continue

        result = evaluate_impulse_candidate(window)

        if result["valid"]:
            result["start_timestamp"] = window[0]["timestamp"]
            result["end_timestamp"] = window[-1]["timestamp"]
            result["last_confirmation_timestamp"] = (
                window[-1]["confirmed_timestamp"]
            )
            candidates.append(result)

    if not candidates:
        return {
            "interval": interval,
            "status": "NO_VALID_IMPULSE",
            "direction": None,
            "confidence_score": 0.0,
            "confidence_type": "HEURISTIC_PATTERN_FIT",
            "confirmed_pivots": len(alternating),
            "candidate": None,
        }

    best = candidates[-1]

    pattern_age_candles = (
        timestamps[-1] - best["end_timestamp"]
    ) // duration

    is_fresh = pattern_age_candles <= 12
    is_high_quality = best["confidence_score"] >= 70.0

    return {
        "interval": interval,
        "status": "VALID_IMPULSE",
        "direction": best["direction"],
        "confidence_score": best["confidence_score"],
        "confidence_type": "HEURISTIC_PATTERN_FIT",
        "confirmed_pivots": len(alternating),
        "pattern_age_candles": pattern_age_candles,
        "is_fresh": is_fresh,
        "is_high_quality": is_high_quality,
        "qualified_for_signal_score": is_fresh and is_high_quality,
        "qualification_rules": {
            "maximum_age_candles": 12,
            "minimum_confidence_score": 70.0,
        },
        "candidate": best,
    }
