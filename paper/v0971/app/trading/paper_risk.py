"""BTC SMA50 paper slot allocation and account risk parameters."""
from math import isclose, isfinite
from app.strategy.native_mode import NATIVE

INITIAL_EQUITY = 1000.0
MARGIN_FRACTION = 0.05
MAX_MARGIN_FRACTION = 0.50
MAX_POSITIONS = 4 if NATIVE else 10
FEE_RATE = 0.0008
BTC_SYMBOL = "BTC-SWAP-USDT"
INTERVALS = ({"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000} if NATIVE else {"5m": 300_000, "15m": 900_000, "1h": 3_600_000})


# Keys are the closed-candle SMA50 directions in 1D, 4H, 1H order.
NATIVE_SLOT_LIMITS = {
    ("BULLISH", "BULLISH", "BULLISH"): (4, 0),
    ("BULLISH", "BULLISH", "BEARISH"): (2, 2),
    ("BULLISH", "BEARISH", "BULLISH"): (3, 1),
    ("BULLISH", "BEARISH", "BEARISH"): (1, 3),
    ("BEARISH", "BULLISH", "BULLISH"): (3, 1),
    ("BEARISH", "BULLISH", "BEARISH"): (1, 3),
    ("BEARISH", "BEARISH", "BULLISH"): (2, 2),
    ("BEARISH", "BEARISH", "BEARISH"): (0, 4),
}

def slot_allocation(intervals):
    def direction(interval):
        item = intervals.get(interval) or {}
        return item.get("direction") if item.get("status") == "VALID" else None

    if NATIVE:
        directions = tuple(direction(tf) for tf in ("1d", "4h", "1h"))
        limits = NATIVE_SLOT_LIMITS.get(directions)
        long_slots, short_slots = limits if limits is not None else (2, 2)
        bias = "MIXED"
        if long_slots > short_slots:
            bias = "BULLISH"
        elif short_slots > long_slots:
            bias = "BEARISH"
        alignment = "FALLBACK"
        if limits is not None:
            alignment = "FULL" if len(set(directions)) == 1 else "PARTIAL"
        return {"bias": bias, "alignment": alignment, "reason": alignment.lower(),
                "same_direction_slots": max(long_slots, short_slots),
                "opposite_direction_slots": min(long_slots, short_slots),
                "long_slots": long_slots, "short_slots": short_slots}
    bias = direction("5m")
    higher = direction("15m"), direction("1h")
    distance = (intervals.get("5m") or {}).get("distance_percent")
    aligned = bias in ("BULLISH", "BEARISH")
    if not aligned or bias not in higher:
        bias, same, opposite, alignment = "MIXED", 5, 5, "FALLBACK"
    elif higher != (bias, bias):
        same, opposite, alignment = 6, 4, "PARTIAL"
    else:
        absolute = abs(distance) if distance is not None else float("inf")
        in_range = ((0.01 <= absolute or isclose(absolute, 0.01, rel_tol=0, abs_tol=1e-12)) and
                    (absolute <= 4 or isclose(absolute, 4, rel_tol=0, abs_tol=1e-12)))
        same, opposite, alignment = (8, 2, "FULL_IN_RANGE") if in_range else (7, 3, "FULL_OUT_OF_RANGE")
    return {"bias": bias, "alignment": alignment, "reason": alignment.lower(),
            "same_direction_slots": same, "opposite_direction_slots": opposite,
            "long_slots": opposite if bias == "BEARISH" else same,
            "short_slots": same if bias == "BEARISH" else opposite}


def btc_intervals(db, as_of_ms, ticker):
    intervals = {}
    for interval, duration in INTERVALS.items():
        end = as_of_ms // duration * duration - duration
        rows = db.execute("""SELECT timestamp,close FROM candles
                           WHERE symbol=? AND interval=? AND timestamp<=?
                           ORDER BY timestamp DESC LIMIT 50""", (BTC_SYMBOL, interval, end)).fetchall()
        if len(rows) != 50 or rows[0][0] != end or rows[-1][0] != end - 49 * duration:
            intervals[interval] = {"status": "MISSING"}
            continue
        close = rows[0][1]
        average = sum(row[1] for row in rows) / 50
        if not isfinite(average) or average <= 0 or not isfinite(close) or close <= 0:
            intervals[interval] = {"status": "INVALID"}
            continue
        price = ticker(BTC_SYMBOL, as_of_ms) if interval == ("1h" if NATIVE else "5m") else None
        intervals[interval] = {
            "status": "VALID", "close": close, "sma50": average,
            "direction": "BULLISH" if close > average else "BEARISH" if close < average else "NEUTRAL",
            "distance_percent": ((price or close) - average) / average * 100,
            "last_closed_at_ms": end + duration,
            "distance_source": "LIVE_TICKER" if price else "CLOSED_CANDLE",
        }
    return intervals

