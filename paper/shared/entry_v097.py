"""One ordered v0.97 entry state machine for the four paper accounts."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import json

TTL_MS = 4 * 60 * 60 * 1000
VERSION = 3
PENDING = ("WAITING_5M_CONFIRMATION", "WAITING_1M_RETEST")


def prepare(db, now_ms):
    """Archive prior pending signals once, without altering trades or events."""
    db.execute("""CREATE TABLE IF NOT EXISTS v097_entry_revision (
        version INTEGER PRIMARY KEY, activated_at_ms INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS v097_entry_state (
        ob_id TEXT PRIMARY KEY, state TEXT NOT NULL
    )""")
    if db.execute("SELECT 1 FROM v097_entry_revision WHERE version=?", (VERSION,)).fetchone():
        return
    for ob_id, status in db.execute("""SELECT ob_id,status FROM ob_setups
                        WHERE status IN (?,?)""", PENDING).fetchall():
        db.execute("UPDATE ob_setups SET status='STRATEGY_REPLACED' WHERE ob_id=?", (ob_id,))
        db.execute("""INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json)
                      VALUES(?,'STRATEGY_REPLACED',?,?)""",
                   (ob_id, now_ms, json.dumps({"previous_status": status, "entry_rule_version": VERSION})))
    db.execute("INSERT INTO v097_entry_revision VALUES(?,?)", (VERSION, now_ms))


def body_lengths(direction, opening, closing, boundary):
    opening, closing, boundary = map(lambda value: Decimal(str(value)), (opening, closing, boundary))
    low, high = sorted((opening, closing))
    if direction == "LONG":
        outside = high - max(low, boundary)
    else:
        outside = min(high, boundary) - low
    return max(Decimal(0), outside), high - low


def swing_stop(direction, swing_price, tick_size):
    tick = Decimal(str(tick_size))
    if not tick.is_finite() or tick <= 0:
        return None
    long = direction == "LONG"
    raw = Decimal(str(swing_price)) * (Decimal("0.9995") if long else Decimal("1.0005"))
    rounded = (raw / tick).to_integral_value(rounding=ROUND_FLOOR if long else ROUND_CEILING) * tick
    return float(rounded) if rounded > 0 else None


class EntryRules:
    def __init__(self, get_db, strategy, activate):
        self.get_db = get_db
        self.strategy = strategy
        self.activate = activate
        self.ticks = {}
        self.structures = {}

    def contracts(self, contracts):
        self.ticks = {c["symbol"]: c["price_tick"] for c in contracts if c.get("price_tick")}
        self.structures.clear()

    def candles_changed(self, symbol):
        self.structures.pop(symbol, None)

    @staticmethod
    def audit(db, setup, kind, timestamp, **details):
        db.execute("""INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json)
                      VALUES(?,?,?,?)""",
                   (setup["ob_id"], kind, timestamp, json.dumps({"entry_rule_version": VERSION, **details})))

    @staticmethod
    def expire(db, now):
        for row in db.execute("""SELECT ob_id,created_at_ms FROM ob_setups WHERE status IN (?,?)
                                 AND created_at_ms+?<=?""", (*PENDING, TTL_MS, now)).fetchall():
            expires = row["created_at_ms"] + TTL_MS
            db.execute("UPDATE ob_setups SET status='EXPIRED' WHERE ob_id=?", (row["ob_id"],))
            EntryRules.audit(db, row, "SETUP_EXPIRED", expires, ttl_ms=TTL_MS)

    def advance_5m(self, now, symbol=None):
        with self.get_db() as db:
            if symbol is None:
                self.expire(db, now)
            query = "SELECT * FROM ob_setups WHERE status='WAITING_5M_CONFIRMATION'"
            args = ()
            if symbol is not None:
                query += " AND symbol=?"
                args = (symbol,)
            for setup in db.execute(query, args).fetchall():
                cursor = setup["last_5m_processed_ms"]
                if cursor is None:
                    cursor = setup["created_at_ms"] // 300_000 * 300_000 - 300_000
                for candle in db.execute("""SELECT timestamp,high,low,close FROM candles
                        WHERE symbol=? AND interval='5m' AND timestamp>? AND timestamp<=?
                        ORDER BY timestamp""", (setup["symbol"], cursor, now - 300_000)).fetchall():
                    opened = candle["timestamp"]
                    closed = opened + 300_000
                    if opened != cursor + 300_000 or closed >= setup["created_at_ms"] + TTL_MS:
                        break
                    cursor = opened
                    db.execute("UPDATE ob_setups SET last_5m_processed_ms=? WHERE ob_id=?", (cursor, setup["ob_id"]))
                    if candle["high"] >= setup["ob_low"] and candle["low"] <= setup["ob_high"]:
                        db.execute("""UPDATE ob_setups SET status='WAITING_1M_RETEST',five_min_confirmed_at_ms=?
                                      WHERE ob_id=?""", (closed, setup["ob_id"]))
                        self.audit(db, setup, "5M_CONFIRMED", closed, candle_open_ms=opened, contact="WICK_OR_BODY",
                                   close_inside=setup["ob_low"] <= candle["close"] <= setup["ob_high"])
                        break

    def structure(self, setup, as_of):
        symbol = setup["symbol"]
        tick_size = self.ticks.get(symbol)
        if tick_size is None:
            return None
        values = self.structures.setdefault(symbol, {})
        key = (setup["ob_id"], as_of)
        if key in values:
            return values[key]
        candles = self.strategy._candles_since(symbol, setup["created_at_ms"], as_of - 60_000)
        wanted = "LOW" if setup["direction"] == "LONG" else "HIGH"
        sign = 1 if wanted == "LOW" else -1
        boundary = setup["ob_low"] if sign > 0 else setup["ob_high"]
        anchor, pivot_ms = boundary, None
        if candles and all(b.timestamp - a.timestamp == 60_000 for a, b in zip(candles, candles[1:])):
            for swing in reversed(self.strategy.confirmed_pivots(candles, "1m")):
                if (swing.kind == wanted and setup["created_at_ms"] < swing.pivot_timestamp
                        and swing.confirmed_timestamp <= as_of and sign * (swing.price - boundary) < 0):
                    anchor, pivot_ms = swing.price, swing.pivot_timestamp
                    break
        stop = swing_stop(setup["direction"], anchor, tick_size)
        values[key] = (stop, pivot_ms) if stop is not None else None
        return values[key]

    def guard(self, db, setup, observed, timestamp, as_of, source):
        structural = self.structure(setup, as_of)
        if structural is None:
            return False
        stop = structural[0]
        long = setup["direction"] == "LONG"
        sign = 1 if long else -1
        entry = setup["ob_high"] if long else setup["ob_low"]
        target = entry + sign * 4 * (abs(entry - stop) + 0.0008 * (entry + stop))
        if target <= 0 or sign * (observed - target) < 0:
            return False
        db.execute("UPDATE ob_setups SET status='CANCELLED_PREENTRY_TP2' WHERE ob_id=?", (setup["ob_id"],))
        self.audit(db, setup, "PREENTRY_TP2_CANCELLED", timestamp, target=target, observed=observed, source=source)
        return True

    def breached(self, db, setup, state, price, now, source):
        sign = 1 if setup["direction"] == "LONG" else -1
        if "stop" not in state or sign * (price - state["stop"]) > 0:
            return False
        db.execute("UPDATE ob_setups SET status='INVALIDATED' WHERE ob_id=?", (setup["ob_id"],))
        self.audit(db, setup, "STRUCTURAL_STOP_BREACHED", now, stop=state["stop"],
                   observed_price=price, source=source)
        return True

    def scan(self, db, setup, state, now):
        cursor = state["cursor"]
        last_open = now // 60_000 * 60_000 - 60_000
        long = setup["direction"] == "LONG"
        edge = setup["ob_high"] if long else setup["ob_low"]
        if cursor >= last_open:
            return True
        for candle in db.execute("""SELECT timestamp,open,high,low,close FROM candles
                                   WHERE symbol=? AND interval='1m' AND timestamp>? AND timestamp<=?
                                   ORDER BY timestamp""", (setup["symbol"], cursor, last_open)).fetchall():
            opened = candle["timestamp"]
            if opened != state["cursor"] + 60_000:
                break
            state["cursor"] = opened
            closed = opened + 60_000
            if (self.guard(db, setup, candle["high" if long else "low"], closed, opened, "CLOSED_1M_EXTREME")
                    or self.guard(db, setup, candle["close"], closed, closed, "CLOSED_1M_CLOSE")):
                return False
            if state.get("confirmed") is not None:
                continue
            close = candle["close"]
            if not state["inside"]:
                if setup["ob_low"] <= close <= setup["ob_high"]:
                    state["inside"] = True
                    self.audit(db, setup, "1M_INSIDE_OB", closed, close=close)
                continue
            if not (close > edge if long else close < edge):
                state.update(outside="0", total="0")
                continue
            outside, total = body_lengths(setup["direction"], candle["open"], close, edge)
            aggregate_outside = outside + Decimal(state["outside"])
            aggregate_total = total + Decimal(state["total"])
            state.update(outside=str(aggregate_outside), total=str(aggregate_total))
            if ((total > 0 and 2 * outside >= total)
                    or (aggregate_total > 0 and 2 * aggregate_outside >= aggregate_total)):
                state["confirmed"] = closed
                db.execute("UPDATE ob_setups SET breakout_close_ms=? WHERE ob_id=?", (closed, setup["ob_id"]))
                self.audit(db, setup, "1M_BREAKOUT_CONFIRMED", closed, outside_body=str(outside), total_body=str(total),
                           aggregate_outside=str(aggregate_outside), aggregate_total=str(aggregate_total))
        return state["cursor"] == last_open

    def tick(self, symbol, price, timestamp):
        with self.get_db() as db:
            rows = db.execute("""SELECT s.*, e.state AS entry_state FROM ob_setups s
                                LEFT JOIN v097_entry_state e ON e.ob_id=s.ob_id
                                WHERE s.symbol=? AND s.status='WAITING_1M_RETEST'
                                  AND s.five_min_confirmed_at_ms<=? AND s.created_at_ms+?>?
                                ORDER BY s.created_at_ms,s.ob_id""",
                              (symbol, timestamp, TTL_MS, timestamp)).fetchall()
            for row in rows:
                setup = dict(row)
                if row["entry_state"]:
                    state = json.loads(row["entry_state"])
                else:
                    five_close = row["five_min_confirmed_at_ms"]
                    candle = db.execute("""SELECT close FROM candles
                        WHERE symbol=? AND interval='5m' AND timestamp=?""",
                                        (symbol, five_close - 300_000)).fetchone()
                    if candle is None:
                        continue
                    state = {"cursor": five_close - 60_000, "outside": "0", "total": "0",
                             "inside": row["ob_low"] <= candle["close"] <= row["ob_high"]}
                previous = dict(state)
                if timestamp <= state.get("tick_ms", -1):
                    continue
                if self.scan(db, setup, state, timestamp):
                    self.advance_tick(db, setup, state, price, timestamp)
                if state != previous:
                    db.execute("INSERT OR REPLACE INTO v097_entry_state VALUES(?,?)",
                               (setup["ob_id"], json.dumps(state, separators=(",", ":"))))

    def advance_tick(self, db, setup, state, price, now):
        as_of = now // 60_000 * 60_000
        if self.guard(db, setup, price, now, as_of, "LIVE_TICK"):
            return
        if state.get("confirmed") is None or now <= state["confirmed"]:
            return
        long = setup["direction"] == "LONG"
        sign = 1 if long else -1
        edge = setup["ob_high"] if long else setup["ob_low"]
        previous = state.get("tick")
        state.update(tick=price, tick_ms=now)
        structure = self.structure(setup, as_of)
        if structure is None:
            return
        stop, pivot_ms = structure
        if self.breached(db, setup, {"stop": stop}, price, now, "LIVE_TICK"):
            return
        if sign * (price - edge) > 0 or (previous is not None and sign * (previous - edge) <= 0):
            return
        setup["touch_count"] = int(setup["touch_count"]) + 1
        db.execute("""UPDATE ob_setups SET touch_count=?,last_touch_at_ms=?,was_inside_ob=?,
                      retest_confirmed_at_ms=?,retest_touch_price=? WHERE ob_id=?""",
                   (setup["touch_count"], now, int(setup["ob_low"] <= price <= setup["ob_high"]),
                    now, price, setup["ob_id"]))
        self.audit(db, setup, "OB_RETEST_CONFIRMED", now, price=price, touch_count=setup["touch_count"])
        setup.update(_v097_stop=stop, _v097_swing_ms=pivot_ms, _v097_trigger=price,
                     _activation_price=edge)
        self.activate(setup, now, edge)
