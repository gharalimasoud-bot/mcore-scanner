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


def slot_allocation(intervals):
    def direction(interval):
        item = intervals.get(interval) or {}
        return item.get("direction") if item.get("status") == "VALID" else None

    if NATIVE:
        bias = direction("1h")
        full = bias in ("BULLISH","BEARISH") and all(direction(tf)==bias for tf in ("4h","1d"))
        same, opposite, alignment = (3,1,"FULL") if full else (2,2,"FALLBACK")
        if not full:
            bias="MIXED"
        return {"bias":bias,"alignment":alignment,"reason":alignment.lower(),
                "same_direction_slots":same,"opposite_direction_slots":opposite,
                "long_slots":opposite if bias=="BEARISH" else same,
                "short_slots":same if bias=="BEARISH" else opposite}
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

