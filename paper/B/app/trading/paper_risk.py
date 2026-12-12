"""Account admission rules shared by all four v0.97 paper engines."""
from math import isclose, isfinite

INITIAL_EQUITY = 1000.0
MARGIN_FRACTION = 0.05
MAX_MARGIN_FRACTION = 0.50
MAX_POSITIONS = 10
FEE_RATE = 0.0008
BTC_SYMBOL = "BTC-SWAP-USDT"
INTERVALS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000}


def slot_allocation(intervals):
    def direction(interval):
        item = intervals.get(interval) or {}
        return item.get("direction") if item.get("status") == "VALID" else None

    bias = direction("5m")
    higher = direction("15m"), direction("1h")
    distance = (intervals.get("5m") or {}).get("distance_percent")
    aligned = bias in ("BULLISH", "BEARISH")
    if aligned and distance is not None:
        aligned = distance > 0 if bias == "BULLISH" else distance < 0
    higher_opposes = higher[0] == higher[1] and higher[0] in ("BULLISH", "BEARISH") and higher[0] != bias
    if not aligned or higher_opposes:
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
        price = ticker(BTC_SYMBOL, as_of_ms) if interval == "5m" else None
        intervals[interval] = {
            "status": "VALID", "close": close, "sma50": average,
            "direction": "BULLISH" if close > average else "BEARISH" if close < average else "NEUTRAL",
            "distance_percent": ((price or close) - average) / average * 100,
            "last_closed_at_ms": end + duration,
            "distance_source": "LIVE_TICKER" if price else "CLOSED_CANDLE",
        }
    return intervals


def admission_margin(db, symbol, direction, as_of_ms, ticker, *, slots=None):
    """Call inside the entry write transaction. Reserve each open position's full margin."""
    active = db.execute("""SELECT symbol,direction,margin_usd,entry_price,remaining_quantity
                         FROM v093_trades WHERE status='ACTIVE'""").fetchall()
    if len(active) >= MAX_POSITIONS or any(row["symbol"] == symbol for row in active):
        return None
    if slots is None:
        slots = slot_allocation(btc_intervals(db, as_of_ms, ticker))
    if sum(row["direction"] == direction for row in active) >= slots[direction.lower() + "_slots"]:
        return None

    initial = db.execute("SELECT value FROM trading_meta WHERE key='initial_equity'").fetchone()
    realized = db.execute("SELECT COALESCE(SUM(realized_pnl),0) FROM v093_trades").fetchone()[0]
    equity = (float(initial[0]) if initial else INITIAL_EQUITY) + realized
    for row in active:
        mark = ticker(row["symbol"], as_of_ms)
        if mark is None:
            candle = db.execute("""SELECT close FROM candles WHERE symbol=? AND interval='1m'
                                AND timestamp<=? ORDER BY timestamp DESC LIMIT 1""",
                                (row["symbol"], as_of_ms - 60_000)).fetchone()
            mark = candle[0] if candle else row["entry_price"]
        entry = row["entry_price"]
        sign = 1 if row["direction"] == "LONG" else -1
        equity += row["remaining_quantity"] * (sign * (mark - entry) - FEE_RATE * (mark + entry))
    margin = equity * MARGIN_FRACTION
    used = sum(row["margin_usd"] for row in active)
    limit = equity * MAX_MARGIN_FRACTION
    if not isfinite(margin) or margin <= 0:
        return None
    if used + margin > limit and not isclose(used + margin, limit, rel_tol=0, abs_tol=1e-10):
        return None
    return margin
