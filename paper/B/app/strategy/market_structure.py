import numpy as np
from app.strategy.indicators import swing_points


def analyze_market_structure(
    highs,
    lows,
    closes,
    left=3,
    right=3,
):
    highs = np.asarray(highs, dtype=np.float64)
    lows = np.asarray(lows, dtype=np.float64)
    closes = np.asarray(closes, dtype=np.float64)

    if not (highs.ndim == lows.ndim == closes.ndim == 1):
        raise ValueError("Inputs must be one-dimensional")

    if not (len(highs) == len(lows) == len(closes)):
        raise ValueError("Unequal input lengths")

    if len(closes) < left + right + 3:
        raise ValueError("Insufficient candles")

    if not all(np.all(np.isfinite(x)) for x in (highs, lows, closes)):
        raise ValueError("Non-finite market data")

    if np.any(highs < lows):
        raise ValueError("Invalid high/low")

    if np.any(highs < closes):
        raise ValueError("Close exceeds high")

    if np.any(lows > closes):
        raise ValueError("Close below low")

    swing_high, swing_low = swing_points(
        highs, lows, left, right
    )

    trend = "NEUTRAL"
    active_high = None
    active_low = None
    events = []

    for i in range(1, len(closes)):

        # A pivot becomes usable only after right-side confirmation.
        pivot_index = i - right

        if pivot_index >= left:
            if swing_high[pivot_index]:
                active_high = {
                    "index": pivot_index,
                    "price": float(highs[pivot_index]),
                    "confirmed_at": i,
                    "broken": False,
                }

            if swing_low[pivot_index]:
                active_low = {
                    "index": pivot_index,
                    "price": float(lows[pivot_index]),
                    "confirmed_at": i,
                    "broken": False,
                }

        bullish_break = (
            active_high is not None
            and not active_high["broken"]
            and i > active_high["confirmed_at"]
            and closes[i - 1] <= active_high["price"]
            and closes[i] > active_high["price"]
        )

        bearish_break = (
            active_low is not None
            and not active_low["broken"]
            and i > active_low["confirmed_at"]
            and closes[i - 1] >= active_low["price"]
            and closes[i] < active_low["price"]
        )

        if bullish_break and bearish_break:
            active_high["broken"] = True
            active_low["broken"] = True

            events.append({
                "index": i,
                "type": "AMBIGUOUS_BREAK",
                "price": float(closes[i]),
                "previous_trend": trend,
                "direction": None,
            })
            continue

        if bullish_break:
            previous_trend = trend
            event_type = (
                "CHoCH" if trend == "BEARISH" else "BOS"
            )

            events.append({
                "index": i,
                "type": event_type,
                "direction": "BULLISH",
                "level": active_high["price"],
                "pivot_index": active_high["index"],
                "confirmed_at": active_high["confirmed_at"],
                "price": float(closes[i]),
                "previous_trend": previous_trend,
            })

            active_high["broken"] = True
            trend = "BULLISH"

        elif bearish_break:
            previous_trend = trend
            event_type = (
                "CHoCH" if trend == "BULLISH" else "BOS"
            )

            events.append({
                "index": i,
                "type": event_type,
                "direction": "BEARISH",
                "level": active_low["price"],
                "pivot_index": active_low["index"],
                "confirmed_at": active_low["confirmed_at"],
                "price": float(closes[i]),
                "previous_trend": previous_trend,
            })

            active_low["broken"] = True
            trend = "BEARISH"

    # Event age is measured in closed candles from the end
    # of the supplied series. No arbitrary freshness threshold.
    for event in events:
        event["age_candles"] = len(closes) - 1 - event["index"]

        if "confirmed_at" in event:
            event["confirmation_age_candles"] = (
                len(closes) - 1 - event["confirmed_at"]
            )
        else:
            event["confirmation_age_candles"] = None

    last_event = events[-1] if events else None

    return {
        "trend": trend,
        "events": events,
        "last_event": last_event,
        "last_event_age_candles": (
            last_event["age_candles"] if last_event else None
        ),
        "active_swing_high": active_high,
        "active_swing_low": active_low,
        "swing_high": swing_high,
        "swing_low": swing_low,
    }
