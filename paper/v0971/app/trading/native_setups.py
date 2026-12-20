"""Native hourly setup stage using the original SQLite tables and transaction layer.

No separate engine, ledger, HTTP API or dashboard. The legacy column/status
names are retained for API compatibility; native candle timestamps are explicit.
Admission remains blocked until native execution and Lab integration pass tests.
"""
import json
from decimal import Decimal
from app.trading.native_retirement import reconcile, retire
from app.trading import v093_service as service
from app.strategy.ob_hybrid import build_hourly_ob, confirmed_pivots
from app.market.candle_repository import load_closed_candles_after

HOUR = 3_600_000
M15 = 900_000
TTL = 12 * HOUR
PENDING = "WAITING_1M_RETEST"  # existing API storage contract


def init_native_setup_schema():
    with service.get_db() as db:
        fields = {r["name"] for r in db.execute("PRAGMA table_info(ob_setups)")}
        for field in ("native_confirmation_cursor_ms", "native_mss_at_ms"):
            if field not in fields:
                db.execute(f"ALTER TABLE ob_setups ADD COLUMN {field} INTEGER")
        for field,kind in (("native_entry_reason","TEXT"),("native_entry_reason_at_ms","INTEGER")):
            if field not in fields:
                db.execute(f"ALTER TABLE ob_setups ADD COLUMN {field} {kind}")
        if "native_mss_level" not in fields:
            db.execute("ALTER TABLE ob_setups ADD COLUMN native_mss_level REAL")

        reconcile(db, PENDING)


def outside_majority(opening, close, low, high):
    """Compare decimal price distances exactly, including the 50% boundary."""
    if low <= close <= high or opening == close:
        return False
    opening,close,low,high = map(lambda x: Decimal(str(x)), (opening,close,low,high))
    bottom,top = sorted((opening,close))
    inside = max(0, min(top,high)-max(bottom,low))
    return 2*inside < top-bottom


def hourly_validity(db, setup, now):
    """Only hourly closes strictly later than the 15m confirmation count."""
    confirmed = setup["retest_confirmed_at_ms"]
    if confirmed is None or now <= confirmed:
        return None
    start = confirmed // HOUR * HOUR
    until = now // HOUR * HOUR
    rows = db.execute("""SELECT timestamp,open,close FROM candles
        WHERE symbol=? AND interval='1h' AND timestamp>=? AND timestamp<?
        ORDER BY timestamp""", (setup["symbol"], start, until)).fetchall()
    for ts, opening, close in rows:
        if outside_majority(opening,close,setup["ob_low"],setup["ob_high"]):
            key = setup["ob_id"]
            retire(db, [key])
            db.execute("UPDATE ob_setups SET status='INVALIDATED' WHERE ob_id=? AND status=?",
                       (key, PENDING))
            service._record_setup_event(key, "OB_INVALIDATED", ts+HOUR,
                {"reason":"1H_BODY_MAJORITY_OUTSIDE_OB","open":opening,"close":close,"timeframe":"1h"})
            return "INVALIDATED"
    if len(rows) != (until-start)//HOUR:
        return "MISSING_HOURLY_CANDLE"
    return None


def closed_source(symbol, tf, as_of, duration, minimum=50):
    rows = service._candles(symbol, tf, as_of, 250)
    expected = as_of // duration * duration - duration
    tail = []
    for c in reversed(rows):
        if c.timestamp != expected:
            break
        tail.append(c)
        expected -= duration
    return list(reversed(tail)) if len(tail) >= minimum else []


def scan_hourly(symbols, now, boot_ms):
    """Only newly closed BOS candles after process boot may produce setups.

    A missing exact-source evaluation/candle leaves the cursor pending for retry.
    A first warmup baselines old history; a restart never replays old entries.
    """
    latest = now // HOUR * HOUR - HOUR
    close_at = latest + HOUR
    created = 0
    for symbol in dict.fromkeys(symbols):
        prior = service._runtime_cursor(symbol, "1h")
        if prior is not None and prior >= latest:
            continue
        h1 = closed_source(symbol, "1h", close_at, HOUR)
        if not h1:
            continue
        if close_at <= boot_ms:
            with service.get_db() as db:
                db.execute("BEGIN IMMEDIATE")
                service._save_cursor(symbol, "1h", latest)
            continue
        m15 = closed_source(symbol, "15m", close_at, M15)
        h4 = closed_source(symbol, "4h", close_at, 4 * HOUR)
        if not m15 or not h4:
            continue
        evaluation = service.get_evaluation_for_source(symbol, latest)
        if evaluation is None:
            continue
        ob = build_hourly_ob(symbol, candles_1h=h1, candles_15m=m15, candles_4h=h4)
        with service.get_db() as db:
            db.execute("BEGIN IMMEDIATE")
            if service._runtime_cursor(symbol, "1h") is not None and service._runtime_cursor(symbol, "1h") >= latest:
                continue
            if ob is not None:
                side = ob.direction.lower()
                score = evaluation.get(side + "_score")
                breakdown = evaluation.get(side + "_breakdown") or {}
                qualified, reason = service.signal_score_gate(ob.score, score)
                exists = db.execute("""SELECT 1 FROM ob_setups WHERE ob_id=?
                    UNION ALL SELECT 1 FROM native_retired_ob WHERE ob_id=?
                    UNION ALL SELECT 1 FROM v093_trades WHERE ob_id=?""",
                    (ob.ob_id,)*3).fetchone()
                if not exists:
                    db.execute("""INSERT INTO ob_setups(
                        ob_id,symbol,direction,ob_high,ob_low,entry,score,score_json,
                        created_at_ms,expires_at_ms,bos_swing_price,status,leverage,
                        last_5m_processed_ms,five_min_confirmed_at_ms,direction_score,
                        direction_score_json,native_confirmation_cursor_ms)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (ob.ob_id,ob.symbol,ob.direction,ob.high,ob.low,ob.entry,
                         ob.score,json.dumps(ob.score_parts),ob.created_at,
                         ob.created_at+TTL,ob.bos_swing_price,
                         PENDING if qualified else "REJECTED_SCORE",5,
                         latest,close_at,score,json.dumps(breakdown),close_at-M15))
                    service._record_setup_event(ob.ob_id,
                        "OB_CREATED" if qualified else "SCORE_GATE_REJECTED",close_at,
                        {"primary_timeframe":"1h","confirmation_timeframe":"15m",
                         "direction_score":score,"ob_score":ob.score,
                         "score_parts":ob.score_parts,"reason":reason,
                         "direction_source_timestamp":latest})
                    created += int(qualified)
            service._save_cursor(symbol, "1h", latest)
    return created


def confirm_hourly(now):
    """Update native setups using distinct subsequent closed 15m candles."""
    changed = 0
    with service.get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        setups = db.execute("""SELECT * FROM ob_setups
            WHERE status=? AND native_confirmation_cursor_ms IS NOT NULL
            ORDER BY created_at_ms,ob_id""", (PENDING,)).fetchall()
        from app.exchange.toobit import stable_base
        for row in setups:
            if stable_base(row["symbol"]):
                continue
            s = dict(row)
            ob = service._ob_from_row(s)
            if hourly_validity(db, s, min(now, s["expires_at_ms"])) == "INVALIDATED":
                changed += 1
                continue
            if now >= s["expires_at_ms"]:
                retire(db, [ob.ob_id])
                service._set_setup_status(ob.ob_id,"EXPIRED")
                service._record_setup_event(ob.ob_id,"EXPIRED",s["expires_at_ms"])
                changed += 1
                continue
            cursor = s["native_confirmation_cursor_ms"]
            rows = load_closed_candles_after(s["symbol"],"15m",now,cursor,limit=100)
            for c in rows:
                if c.timestamp != cursor+M15:
                    break  # do not arm an entry over a missing candle
                stamp = c.timestamp+M15
                if stamp >= s["expires_at_ms"]:
                    retire(db, [ob.ob_id])
                    service._set_setup_status(ob.ob_id,"EXPIRED")
                    service._record_setup_event(ob.ob_id,"EXPIRED",stamp)
                    changed += 1
                    break
                if s["retest_confirmed_at_ms"] is not None and c.low <= ob.entry <= c.high:
                    s["touch_count"] += 1
                    db.execute("UPDATE ob_setups SET touch_count=?,last_touch_at_ms=? WHERE ob_id=?",
                               (s["touch_count"],stamp,ob.ob_id))
                    service._record_setup_event(ob.ob_id,"OB_RETEST",stamp,{"touch_count":s["touch_count"]})
                if s["retest_confirmed_at_ms"] is None and ob.low <= c.close <= ob.high:
                    s["retest_confirmed_at_ms"] = stamp
                    db.execute("UPDATE ob_setups SET retest_confirmed_at_ms=? WHERE ob_id=?",(stamp,ob.ob_id))
                    service._record_setup_event(ob.ob_id,"15M_CLOSED_INSIDE_OB",stamp,{"close":c.close})
                    changed += 1
                    # Catch up in this pass if confirmation arrived late.
                    if hourly_validity(db,s,now)=="INVALIDATED":
                        changed += 1
                        break
                elif (s["retest_confirmed_at_ms"] is not None
                      and s["native_mss_at_ms"] is None
                      and c.timestamp >= s["retest_confirmed_at_ms"]):
                    history = closed_source(s["symbol"],"15m",c.timestamp,M15)
                    wanted = "HIGH" if ob.direction=="LONG" else "LOW"
                    pivots = [p for p in confirmed_pivots(history,"15m")
                              if p.kind==wanted and p.pivot_timestamp>=ob.created_at
                              and p.confirmed_timestamp<=c.timestamp]
                    if pivots and history:
                        p = max(pivots,key=lambda x:x.pivot_timestamp)
                        sign = 1 if ob.direction=="LONG" else -1
                        if sign*(history[-1].close-p.price)<=0<sign*(c.close-p.price):
                            s["native_mss_at_ms"] = stamp
                            db.execute("UPDATE ob_setups SET native_mss_at_ms=?,native_mss_level=? WHERE ob_id=?",
                                       (stamp,p.price,ob.ob_id))
                            service._record_setup_event(ob.ob_id,"15M_MSS_CONFIRMED",stamp,{"level":p.price})
                            changed += 1
                cursor = c.timestamp
                db.execute("UPDATE ob_setups SET native_confirmation_cursor_ms=? WHERE ob_id=?",(cursor,ob.ob_id))
    return changed
