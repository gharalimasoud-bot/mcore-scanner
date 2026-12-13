"""Persistence and live-candle orchestration for M-CORE v0.93 OB Hybrid."""
from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import fcntl
import json
import uuid
import time
from math import isclose, isfinite
from typing import Iterable

from app.core import database
from app.core.database import get_db
from app.signals.evaluation_repository import get_evaluation_for_source
from app.market.candle_repository import latest_closed_timestamps, load_closed_candles, load_closed_candles_after
from app.strategy.ob_hybrid import (
    PAPER_FEE_RATE, TARGET_RR, net_pnl, net_target_prices,
    Candle, OrderBlock, Trade, Swing, build_hybrid_ob, atr, confirmed_pivots,
    confirmation_body_percent,
    LEVERAGE, MAX_STOP_DISTANCE_ATR, calculate_initial_stop, calculate_cycle_stop,
)

from app.trading.paper_profile import DIRECTION_MINIMUM, OB_MINIMUM_EXCLUSIVE
from app.trading import corrective_v097
from app.trading.paper_risk import INITIAL_EQUITY, admission_margin, btc_intervals, slot_allocation
SETUP_TTL_MS = 4 * 60 * 60 * 1000
MIN_WAITING_OB_SCORE = OB_MINIMUM_EXCLUSIVE
STRATEGY_REVISION = "v093-5m-primary-v0965-entry"


def _candles(symbol: str, timeframe: str, server_time: int, limit: int = 250) -> list[Candle]:
    raw = load_closed_candles(symbol, timeframe, server_time, limit=limit)
    return [Candle(c.timestamp, c.open, c.high, c.low, c.close, c.volume) for c in raw]


def init_v093_schema() -> None:
    with get_db() as db:
        db.execute("CREATE TABLE IF NOT EXISTS trading_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS v093_runtime_cursor (
            symbol TEXT NOT NULL,
            interval TEXT NOT NULL,
            last_timestamp INTEGER NOT NULL,
            PRIMARY KEY(symbol, interval)
        );
        CREATE TABLE IF NOT EXISTS ob_setups (
            ob_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL CHECK(direction IN ('LONG','SHORT')),
            ob_high REAL NOT NULL,
            ob_low REAL NOT NULL,
            entry REAL NOT NULL,
            score REAL NOT NULL,
            score_json TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            expires_at_ms INTEGER,
            bos_swing_price REAL NOT NULL,
            status TEXT NOT NULL,
            touch_count INTEGER NOT NULL DEFAULT 0,
            last_touch_at_ms INTEGER,
            was_inside_ob INTEGER NOT NULL DEFAULT 0,
            last_5m_processed_ms INTEGER,
            five_min_confirmed_at_ms INTEGER,
            entry_activated_at_ms INTEGER,
            initial_stop REAL,
            stop_pending_since_ms INTEGER,
            stop_set_at_ms INTEGER,
            targets_json TEXT,
            margin_usd REAL,
            leverage REAL NOT NULL DEFAULT 10,
            trade_id TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_ob_setups_status_symbol
            ON ob_setups(status, symbol);
        CREATE TABLE IF NOT EXISTS v093_trades (
            trade_id TEXT PRIMARY KEY,
            ob_id TEXT NOT NULL UNIQUE,
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL CHECK(direction IN ('LONG','SHORT')),
            entry_price REAL NOT NULL,
            margin_usd REAL NOT NULL,
            leverage REAL NOT NULL DEFAULT 10,
            initial_quantity REAL NOT NULL,
            remaining_quantity REAL NOT NULL,
            initial_stop REAL,
            stop_loss REAL,
            targets_json TEXT NOT NULL DEFAULT '[]',
            target_index INTEGER NOT NULL DEFAULT 0,
            realized_pnl REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            opened_at_ms INTEGER NOT NULL,
            closed_at_ms INTEGER,
            stop_pending_since_ms INTEGER,
            stop_updates_json TEXT NOT NULL DEFAULT '[]',
            cycle_number INTEGER NOT NULL DEFAULT 0,
            cycle_entry_price REAL,
            cycle_pending_since_ms INTEGER,
            entry_ob_score REAL NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_v093_trades_status_symbol
            ON v093_trades(status, symbol);
        CREATE TABLE IF NOT EXISTS v093_trade_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            timestamp_ms INTEGER NOT NULL,
            price REAL,
            pnl REAL,
            details_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS v093_setup_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ob_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            timestamp_ms INTEGER NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}'
        );
        """)
        trade_columns = {r["name"] for r in db.execute("PRAGMA table_info(v093_trades)").fetchall()}
        for name, declaration in (
            ("cycle_number", "INTEGER NOT NULL DEFAULT 0"),
            ("cycle_entry_price", "REAL"),
            ("cycle_pending_since_ms", "INTEGER"),
            ("capacity_released", "INTEGER NOT NULL DEFAULT 0"),
            ("entry_ob_score", "REAL NOT NULL DEFAULT 0"),
            ("btc_sma_snapshot_json", "TEXT"),
        ):
            if name not in trade_columns:
                db.execute(f"ALTER TABLE v093_trades ADD COLUMN {name} {declaration}")
        columns = {r["name"] for r in db.execute("PRAGMA table_info(ob_setups)").fetchall()}
        for name, declaration in (
            ("expires_at_ms", "INTEGER"),
            ("direction_score", "REAL"),
            ("breakout_close_ms", "INTEGER"),
            ("retest_direct_entry", "INTEGER"),
            ("retest_touch_price", "REAL"),
            ("retest_confirmed_at_ms", "INTEGER"),
            ("entry_review_cursor_ms", "INTEGER"),
            ("entry_last_tick_ms", "INTEGER"),
            ("preentry_tp2_ambiguous", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name not in columns:
                db.execute(f"ALTER TABLE ob_setups ADD COLUMN {name} {declaration}")
        db.execute("UPDATE ob_setups SET expires_at_ms=created_at_ms+? WHERE expires_at_ms IS NULL",
                   (SETUP_TTL_MS,))

        now_ms = int(time.time() * 1000)
        low_pending = db.execute(
            """
            SELECT ob_id, score, touch_count
            FROM ob_setups
            WHERE status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')
              AND MAX(0.0, score - MAX(0, touch_count - 1) * 20.0) <= ?
            """,
            (MIN_WAITING_OB_SCORE,),
        ).fetchall()
        for row in low_pending:
            quality = max(
                0.0,
                float(row["score"]) - max(0, int(row["touch_count"] or 0) - 1) * 20.0,
            )
            db.execute(
                "UPDATE ob_setups SET status='REJECTED_LOW_OB_SCORE' WHERE ob_id=?",
                (row["ob_id"],),
            )
            db.execute(
                "INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json) "
                "VALUES(?,?,?,?)",
                (row["ob_id"], "OB_SCORE_REJECTED", now_ms,
                 json.dumps({"quality_score": quality,
                             "minimum_exclusive": MIN_WAITING_OB_SCORE,
                             "reason": "startup_waiting_cleanup"})),
            )
        revision_row = db.execute(
            "SELECT value FROM trading_meta WHERE key='strategy_revision'"
        ).fetchone()
        if revision_row is None or revision_row["value"] != STRATEGY_REVISION:
            # Early entry confirmations from a different revision are ineligible.
            legacy_pending = db.execute(
                """SELECT ob_id FROM ob_setups
                   WHERE status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')"""
            ).fetchall()
            legacy_ids = [r["ob_id"] for r in legacy_pending]
            if legacy_ids:
                marks = ",".join("?" for _ in legacy_ids)
                db.execute(
                    f"UPDATE ob_setups SET status='STRATEGY_REPLACED' WHERE ob_id IN ({marks})",
                    legacy_ids,
                )
                db.executemany(
                    """INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json)
                       VALUES(?,'STRATEGY_REPLACED',?,?)""",
                    [(ob_id, now_ms, json.dumps({
                        "previous": revision_row["value"] if revision_row else None,
                        "current": STRATEGY_REVISION,
                    })) for ob_id in legacy_ids],
                )
            db.execute(
                "INSERT OR REPLACE INTO trading_meta(key,value) VALUES('strategy_revision',?)",
                (STRATEGY_REVISION,),
            )
        # v0.93 is fixed at 10x. Old UI leverage controls are not authoritative.
        db.execute("INSERT OR REPLACE INTO system_state(key,value) VALUES('leverage','10')")
        db.execute("INSERT OR REPLACE INTO trading_meta(key,value) VALUES('leverage','10')")
        db.execute("INSERT OR IGNORE INTO trading_meta(key,value) VALUES('initial_equity','1000')")
        db.execute("INSERT OR IGNORE INTO trading_meta(key,value) VALUES('allocation_percent','5')")
        db.execute("""
            CREATE TABLE IF NOT EXISTS v093_equity_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_ms INTEGER NOT NULL UNIQUE,
                initial_equity_usd REAL NOT NULL,
                equity_usd REAL NOT NULL,
                realized_pnl_usd REAL NOT NULL,
                unrealized_pnl_usd REAL NOT NULL,
                change_percent REAL NOT NULL
            )
        """)


def record_equity_snapshot(timestamp_ms: int) -> bool:
    """Persist one whole-account equity point at most once per 60 seconds."""
    timestamp_ms = int(timestamp_ms)
    with get_db() as db:
        last = db.execute(
            "SELECT timestamp_ms FROM v093_equity_snapshots ORDER BY timestamp_ms DESC LIMIT 1"
        ).fetchone()
        if last and timestamp_ms - int(last[0]) < 60_000:
            return False

    trades = list_v093_trades()
    active = [t for t in trades if t["status"] == "ACTIVE"]
    realized = sum(float(t.get("realized_pnl") or 0) for t in trades)
    unrealized = sum(float(t.get("unrealized_pnl") or 0) for t in active)

    with get_db() as db:
        row = db.execute(
            "SELECT value FROM trading_meta WHERE key='initial_equity'"
        ).fetchone()
        initial = float(row[0]) if row else INITIAL_EQUITY
        equity = initial + realized + unrealized
        change = ((equity / initial) - 1.0) * 100.0 if initial > 0 else 0.0

        # Recheck inside the write transaction to prevent duplicate concurrent inserts.
        last = db.execute(
            "SELECT timestamp_ms FROM v093_equity_snapshots ORDER BY timestamp_ms DESC LIMIT 1"
        ).fetchone()
        if last and timestamp_ms - int(last[0]) < 60_000:
            return False

        db.execute("""
            INSERT OR IGNORE INTO v093_equity_snapshots
            (timestamp_ms,initial_equity_usd,equity_usd,realized_pnl_usd,
             unrealized_pnl_usd,change_percent)
            VALUES(?,?,?,?,?,?)
        """, (timestamp_ms, initial, equity, realized, unrealized, change))
    return True


def list_equity_snapshots() -> list[dict]:
    with get_db() as db:
        rows = db.execute("""
            SELECT timestamp_ms,initial_equity_usd,equity_usd,
                   realized_pnl_usd,unrealized_pnl_usd,change_percent
            FROM v093_equity_snapshots
            ORDER BY timestamp_ms
        """).fetchall()
    return [dict(row) for row in rows]


def _runtime_cursor(symbol: str, interval: str) -> int | None:
    with get_db() as db:
        row = db.execute("SELECT last_timestamp FROM v093_runtime_cursor WHERE symbol=? AND interval=?",
                         (symbol, interval)).fetchone()
    return int(row[0]) if row else None


def _save_cursor(symbol: str, interval: str, timestamp: int) -> None:
    with get_db() as db:
        db.execute("""INSERT INTO v093_runtime_cursor(symbol,interval,last_timestamp) VALUES(?,?,?)
                    ON CONFLICT(symbol,interval) DO UPDATE SET last_timestamp=excluded.last_timestamp""",
                  (symbol, interval, timestamp))


def initialize_live_cursors(symbols: Iterable[str], server_time: int) -> None:
    """Baseline each newly watched symbol at the latest closed 5m candle.

    This deliberately does not replay historical candles into new setups.
    """
    symbols = list(dict.fromkeys(symbols))
    duration = 5 * 60 * 1000
    latest_closed = ((server_time // duration) * duration) - duration
    if not symbols:
        with get_db() as db:
            db.execute(
                "UPDATE v093_runtime_cursor SET last_timestamp=? "
                "WHERE interval='5m' AND last_timestamp<?",
                (latest_closed, latest_closed),
            )
        return
    marks = ",".join("?" for _ in symbols)
    with get_db() as db:
        existing = {r[0] for r in db.execute(
            "SELECT symbol FROM v093_runtime_cursor WHERE interval='5m'"
        ).fetchall()}
        missing = [symbol for symbol in symbols if symbol not in existing]
        if missing:
            rows = latest_closed_timestamps(db, missing, "5m", latest_closed)
            db.executemany(
                "INSERT OR IGNORE INTO v093_runtime_cursor(symbol,interval,last_timestamp) VALUES(?,'5m',?)",
                [(r["symbol"], int(r["ts"])) for r in rows if r["ts"] is not None],
            )
        # Advance scanner cursors for symbols no longer in Watchlist so a later
        # re-entry cannot replay candles from the period they were excluded.
        if symbols:
            db.execute(
                f"UPDATE v093_runtime_cursor SET last_timestamp=? "
                f"WHERE interval='5m' AND symbol NOT IN ({marks}) AND last_timestamp<?",
                [latest_closed, *symbols, latest_closed],
            )
        else:
            db.execute(
                "UPDATE v093_runtime_cursor SET last_timestamp=? "
                "WHERE interval='5m' AND last_timestamp<?",
                (latest_closed, latest_closed),
            )


def _record_setup_event(
    ob_id: str, event_type: str, timestamp: int, details: dict | None = None, *, connection=None,
) -> None:
    if connection is None:
        with get_db() as db:
            _record_setup_event(ob_id, event_type, timestamp, details, connection=db)
        return
    connection.execute(
        "INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json) VALUES(?,?,?,?)",
        (ob_id, event_type, timestamp, json.dumps(details or {}, separators=(",", ":"))),
    )


def process_new_5m_bos(symbols: Iterable[str], server_time: int) -> int:
    """Create OB setups only from newly closed 5m candles of Watchlist symbols."""
    symbols = list(dict.fromkeys(symbols))
    if not symbols:
        return 0
    duration_5m, duration_15m, duration_1h = 300_000, 900_000, 3_600_000
    latest_closed = ((server_time // duration_5m) * duration_5m) - duration_5m
    marks = ",".join("?" for _ in symbols)
    with get_db() as db:
        latest_rows = latest_closed_timestamps(db, symbols, "5m", latest_closed)
        cursor_rows = db.execute(
            f"SELECT symbol,last_timestamp FROM v093_runtime_cursor "
            f"WHERE interval='5m' AND symbol IN ({marks})", symbols
        ).fetchall()
    latest = {r["symbol"]: int(r["ts"]) for r in latest_rows if r["ts"] is not None}
    cursors = {r["symbol"]: int(r["last_timestamp"]) for r in cursor_rows}
    for symbol, ts in latest.items():
        if symbol not in cursors:
            _save_cursor(symbol, "5m", ts)
            cursors[symbol] = ts

    created = 0
    for symbol in symbols:
        cursor = cursors.get(symbol)
        if cursor is None or latest.get(symbol, cursor) <= cursor:
            continue
        candles_5m = _candles(symbol, "5m", server_time, 1000)
        candles_15m_all = _candles(symbol, "15m", server_time, 1000)
        candles_1h_all = _candles(symbol, "1h", server_time, 1000)
        new_candles = [c for c in candles_5m if cursor < c.timestamp <= latest[symbol]]
        expected = cursor + duration_5m
        for candle in new_candles:
            if candle.timestamp != expected:
                break
            close_time = candle.timestamp + duration_5m
            m5_prefix = [c for c in candles_5m if c.timestamp <= candle.timestamp]
            expected_15m_timestamp = (
                (close_time // duration_15m) * duration_15m
            ) - duration_15m
            m15_prefix = [c for c in candles_15m_all
                          if c.timestamp + duration_15m <= close_time]
            h1_prefix = [c for c in candles_1h_all
                         if c.timestamp + duration_1h <= close_time]
            ob = build_hybrid_ob(
                symbol, candles_5m=m5_prefix,
                candles_15m=m15_prefix, candles_1h=h1_prefix,
            )
            _save_cursor(symbol, "5m", candle.timestamp)
            expected += duration_5m
            if ob is None:
                continue
            direction_source_timestamp = (
                expected_15m_timestamp
                if any(c.timestamp == expected_15m_timestamp for c in m15_prefix)
                else None
            )
            direction_evaluation = (
                get_evaluation_for_source(symbol, direction_source_timestamp)
                if direction_source_timestamp is not None
                else None
            )

            direction_score = None
            if direction_evaluation is not None:
                score_key = "long_score" if ob.direction == "LONG" else "short_score"
                direction_score = direction_evaluation.get(score_key)

            if float(ob.score) <= MIN_WAITING_OB_SCORE:
                setup_status = "REJECTED_LOW_OB_SCORE"
            elif direction_evaluation is None:
                setup_status = "REJECTED_NO_DIRECTION_EVALUATION"
            elif direction_score is None or float(direction_score) < DIRECTION_MINIMUM:
                setup_status = "REJECTED_LOW_DIRECTION_SCORE"
            else:
                setup_status = "WAITING_5M_CONFIRMATION"
            with get_db() as db:
                existing = db.execute(
                    "SELECT 1 FROM ob_setups WHERE ob_id=?", (ob.ob_id,)
                ).fetchone()
                if existing:
                    continue
                db.execute(
                    """INSERT INTO ob_setups(
                        ob_id,symbol,direction,ob_high,ob_low,entry,score,score_json,
                        created_at_ms,expires_at_ms,bos_swing_price,status,leverage,last_5m_processed_ms,direction_score)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (ob.ob_id, ob.symbol, ob.direction, ob.high, ob.low, ob.entry,
                     ob.score, json.dumps(ob.score_parts), ob.created_at,
                     ob.created_at + SETUP_TTL_MS, ob.bos_swing_price,
                     setup_status, LEVERAGE, candle.timestamp, direction_score),
                )
            lower_1m = _candles(symbol, "1m", server_time, 1)
            if lower_1m:
                _save_cursor(symbol, "1m", lower_1m[-1].timestamp)
            else:
                _save_cursor(symbol, "1m", max(0, ob.created_at - 60_000))
            _record_setup_event(
                ob.ob_id, "OB_CREATED", ob.created_at,
                {"primary_timeframe": "5m", "score": ob.score,
                 "parts": ob.score_parts, "high": ob.high, "low": ob.low,
                 "entry": ob.entry, "expires_at_ms": ob.created_at + SETUP_TTL_MS,
                 "direction": ob.direction,
                 "direction_score": direction_score,
                 "direction_source_timestamp": direction_source_timestamp},
            )
            if setup_status == "REJECTED_LOW_OB_SCORE":
                _record_setup_event(
                    ob.ob_id, "OB_SCORE_REJECTED", ob.created_at,
                    {"quality_score": float(ob.score),
                     "minimum_exclusive": MIN_WAITING_OB_SCORE,
                     "reason": "initial_ob_score"},
                )
            elif setup_status == "REJECTED_NO_DIRECTION_EVALUATION":
                _record_setup_event(
                    ob.ob_id, "OB_DIRECTION_EVALUATION_MISSING", ob.created_at,
                    {"direction": ob.direction,
                     "required_source_timestamp": direction_source_timestamp,
                     "reason": "no_exact_source_evaluation"},
                )
            elif setup_status == "REJECTED_LOW_DIRECTION_SCORE":
                _record_setup_event(
                    ob.ob_id, "OB_DIRECTION_SCORE_REJECTED", ob.created_at,
                    {"direction": ob.direction,
                     "direction_score": direction_score,
                     "minimum_inclusive": DIRECTION_MINIMUM,
                     "source_timestamp": direction_source_timestamp,
                     "reason": "direction_score_below_threshold"},
                )
            created += 1
    return created


def expire_unactivated_setups(server_time: int) -> int:
    """Archive expired pending setups while leaving active trades alone."""
    expired = []
    with get_db() as db:
        rows = db.execute(
            """SELECT ob_id FROM ob_setups
               WHERE status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')
                 AND COALESCE(expires_at_ms,created_at_ms+?)<=?""",
            (SETUP_TTL_MS, int(server_time)),
        ).fetchall()
        expired = [r["ob_id"] for r in rows]
        if expired:
            marks = ",".join("?" for _ in expired)
            db.execute(
                f"UPDATE ob_setups SET status='EXPIRED' WHERE ob_id IN ({marks})",
                expired,
            )
    for ob_id in expired:
        _record_setup_event(ob_id, "SETUP_EXPIRED", int(server_time),
                            {"reason": "4h_unactivated_lifetime"})
    return len(expired)


def _load_waiting_setups(statuses: tuple[str, ...]) -> list[dict]:
    marks = ",".join("?" for _ in statuses)
    with get_db() as db:
        rows = db.execute(f"SELECT * FROM ob_setups WHERE status IN ({marks}) ORDER BY created_at_ms",
                          statuses).fetchall()
    return [dict(r) for r in rows]


def process_new_5m_candles(symbols: Iterable[str], server_time: int) -> int:
    expire_unactivated_setups(server_time)
    confirmed = 0
    statuses = ("WAITING_5M_CONFIRMATION", "WAITING_1M_RETEST")
    all_setups = _load_waiting_setups(statuses)
    for setup in all_setups:
        stored_cursor = setup.get("last_5m_processed_ms")
        cursor = int(stored_cursor if stored_cursor is not None else setup["created_at_ms"] - 300_000)
        while True:
            raw_batch = load_closed_candles_after(setup["symbol"], "5m", server_time, cursor, limit=500)
            batch = [Candle(c.timestamp, c.open, c.high, c.low, c.close, c.volume) for c in raw_batch]
            if not batch:
                break
            stopped_on_gap = False
            for c in batch:
                expected = cursor + 300_000
                if c.timestamp != expected:
                    stopped_on_gap = True
                    break
                cursor = c.timestamp
                with get_db() as db:
                    db.execute(
                        "UPDATE ob_setups SET last_5m_processed_ms=? WHERE ob_id=?",
                        (c.timestamp, setup["ob_id"]),
                    )
                setup["last_5m_processed_ms"] = c.timestamp

                if setup["status"] == "WAITING_5M_CONFIRMATION":
                    boundary = setup["ob_high"] if setup["direction"] == "LONG" else setup["ob_low"]
                    percent = confirmation_body_percent(c, setup["direction"], boundary)
                    if setup["ob_low"] <= c.close <= setup["ob_high"]:
                        with get_db() as db:
                            confirmation_close_ms = c.timestamp + 300_000
                            db.execute("UPDATE ob_setups SET status='WAITING_1M_RETEST', five_min_confirmed_at_ms=? WHERE ob_id=?",
                                       (confirmation_close_ms, setup["ob_id"]))
                        setup["status"] = "WAITING_1M_RETEST"
                        setup["five_min_confirmed_at_ms"] = confirmation_close_ms
                        _record_setup_event(setup["ob_id"], "5M_CONFIRMED", confirmation_close_ms,
                                            {"close": c.close, "body_outside_percent": percent, "entry_rule_version": 1})
                        confirmed += 1
            if stopped_on_gap:
                break
            if len(batch) < 500:
                break
    return confirmed


def _ob_from_row(row: dict) -> OrderBlock:
    return OrderBlock(row["ob_id"], row["symbol"], row["direction"], row["ob_high"],
                      row["ob_low"], row["created_at_ms"], row["bos_swing_price"],
                      row["score"], json.loads(row["score_json"]), row["touch_count"],
                      row["status"] == "INVALIDATED", row["five_min_confirmed_at_ms"],
                      row["entry"])


def _set_setup_status(ob_id: str, status: str) -> None:
    with get_db() as db:
        db.execute("UPDATE ob_setups SET status=? WHERE ob_id=?", (status, ob_id))


# Workers update this from their identical, ordered market stream.
_latest_ticks: dict[str, tuple[float, int]] = {}


def observe_market_tick(symbol: str, price: float, timestamp: int) -> None:
    _latest_ticks[symbol] = (price, timestamp)


def _paper_mark(symbol: str, as_of_ms: int) -> float | None:
    price, timestamp = _latest_ticks.get(symbol, (0.0, -1))
    if 0 <= as_of_ms - timestamp <= 30_000 and isfinite(price) and price > 0:
        return price
    return None


def _candles_since(symbol: str, start_timestamp: int, end_timestamp: int, limit: int = 10_000) -> list[Candle]:
    """Load closed 1m candles from just before the OB timestamp through this candle."""
    start = max(0, int(start_timestamp) - 120_000)
    with get_db() as db:
        rows = db.execute("""SELECT timestamp,open,high,low,close,volume FROM candles
            WHERE symbol=? AND interval='1m' AND timestamp>=? AND timestamp<=?
            ORDER BY timestamp DESC LIMIT ?""",
            (symbol, start, int(end_timestamp), int(limit))).fetchall()
    rows.reverse()
    return [Candle(r["timestamp"],r["open"],r["high"],r["low"],r["close"],r["volume"]) for r in rows]


def _activate_setup(setup: dict, activation_at_ms: int, price: float) -> bool:
    entry_ob_score = max(
        0.0,
        float(setup["score"]) - max(0, int(setup.get("touch_count") or 0) - 1) * 20.0
    )
    if entry_ob_score <= MIN_WAITING_OB_SCORE:
        _set_setup_status(setup["ob_id"], "REJECTED_LOW_OB_SCORE")
        _record_setup_event(
            setup["ob_id"], "OB_SCORE_REJECTED", activation_at_ms,
            {"entry_ob_score": entry_ob_score, "minimum_exclusive": MIN_WAITING_OB_SCORE}
        )
        return False

    with get_db() as db:
        if admission_margin(db, setup["symbol"], setup["direction"], activation_at_ms, _paper_mark) is None:
            return False
    revised_stop = setup.get("_v097_stop")
    if revised_stop is None:
        candles_1m = _candles_since(setup["symbol"], setup["created_at_ms"], activation_at_ms // 60_000 * 60_000 - 60_000)
        # Use a 1m swing confirmed at/before entry, formed after the OB break.
        pivots = [p for p in confirmed_pivots(candles_1m, "1m")
                  if p.pivot_timestamp > setup["created_at_ms"] and p.confirmed_timestamp <= activation_at_ms]
        wanted = "LOW" if setup["direction"] == "LONG" else "HIGH"
        swing = next((p for p in reversed(pivots) if p.kind == wanted), None)
        if swing:
            average = atr(candles_1m, 14) or swing.atr_at_pivot
            candidate = calculate_initial_stop(setup["direction"], swing, _ob_from_row(setup), average)
            if average > 0 and abs(price - candidate) > MAX_STOP_DISTANCE_ATR * average:
                _set_setup_status(setup["ob_id"], "REJECTED_STOP_TOO_WIDE")
                _record_setup_event(setup["ob_id"], "STOP_DISTANCE_REJECTED", activation_at_ms,
                                    {"distance": abs(price - candidate), "max_atr": MAX_STOP_DISTANCE_ATR})
                return False
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT status FROM ob_setups WHERE ob_id=?", (setup["ob_id"],)).fetchone()
        if current is None or current["status"] != "WAITING_1M_RETEST":
            return False
        intervals = btc_intervals(db, activation_at_ms, _paper_mark)
        allocation = slot_allocation(intervals)
        margin = admission_margin(db, setup["symbol"], setup["direction"], activation_at_ms,
                                  _paper_mark, slots=allocation)
        if margin is None:
            return False
        trade = Trade(uuid.uuid4().hex, setup["symbol"], setup["direction"], price,
                      margin, LEVERAGE, fee_rate=PAPER_FEE_RATE)
        trade.stop_pending_since = activation_at_ms
        if revised_stop is not None:
            trade.set_initial_stop(revised_stop, activation_at_ms, corrective_v097.ENTRY_STOP_REASON)
        elif swing:
            trade.update_stop_after_confirmed_swing(swing, _ob_from_row(setup), average,
                                                    recorded_at_ms=activation_at_ms)
        db.execute("""INSERT INTO v093_trades(
            trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,
            initial_quantity,remaining_quantity,initial_stop,stop_loss,targets_json,
            target_index,realized_pnl,status,opened_at_ms,stop_pending_since_ms,stop_updates_json,
            cycle_number,cycle_entry_price,cycle_pending_since_ms,entry_ob_score,btc_sma_snapshot_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (trade.trade_id, setup["ob_id"], setup["symbol"], setup["direction"],
             trade.entry, margin, LEVERAGE, trade.initial_quantity, trade.remaining_quantity,
             trade.initial_stop, trade.stop, json.dumps(trade.targets), trade.target_index,
             0.0, "ACTIVE", activation_at_ms, trade.stop_pending_since,
             json.dumps(trade.stop_updates), trade.cycle_number, trade.cycle_entry_price,
             trade.cycle_pending_since_ms, entry_ob_score, json.dumps({"intervals": intervals, **allocation})))
        db.execute("""UPDATE ob_setups SET status='ACTIVE',entry_activated_at_ms=?,margin_usd=?,trade_id=?,
                    initial_stop=?,stop_set_at_ms=?,stop_pending_since_ms=?,targets_json=? WHERE ob_id=?""",
                   (activation_at_ms, margin, trade.trade_id, trade.stop,
                    trade.stop_updates[-1]["timestamp"] if trade.stop_updates else None,
                    trade.stop_pending_since, json.dumps(trade.targets), setup["ob_id"]))
    _record_setup_event(setup["ob_id"], "TRADE_ACTIVATED", activation_at_ms,
                        {"trade_id": trade.trade_id, "margin_usd": margin,
                         "entry_ob_score": entry_ob_score,
                         "stop_pending": trade.stop is None,
                         **({"trigger_tick_price": setup["_v097_trigger"], "trigger_tick_ms": activation_at_ms,
                             "entry_reference": price, "swing_at_ms": setup["_v097_swing_ms"],
                             "entry_rule_version": 3} if revised_stop is not None else {})})
    return True


_price_ticks: dict[str, str] = {}


def update_price_ticks(contracts) -> None:
    global _price_ticks
    _price_ticks = {item["symbol"]: item["price_tick"] for item in contracts if item.get("price_tick")}


def process_entry_tick(symbol: str, price: float, timestamp: int) -> int:
    if not isfinite(price) or price <= 0:
        return 0
    with _trade_writer():
        return _process_entry_tick(symbol, price, timestamp)


def _v0965_body_outside(direction: str, candle: Candle, boundary: float) -> bool:
    """Compare exact decimal distances so a half body stays in the tick branch."""
    opening, closing, edge = map(lambda value: Decimal(str(value)),
                                 (candle.open, candle.close, boundary))
    low, high = sorted((opening, closing))
    outside = high - max(low, edge) if direction == "LONG" else min(high, edge) - low
    return 2 * outside > high - low


def _v0965_hypothetical_tp2(setup: dict, as_of_ms: int) -> float | None:
    """Project the existing structural target ladder from the planned OB entry."""
    candles = _candles_since(setup["symbol"], setup["created_at_ms"], as_of_ms - 60_000)
    if not candles or candles[-1].timestamp + 60_000 != as_of_ms:
        return None
    if any(b.timestamp - a.timestamp != 60_000 for a, b in zip(candles, candles[1:])):
        return None
    wanted = "LOW" if setup["direction"] == "LONG" else "HIGH"
    swing = next((p for p in reversed(confirmed_pivots(candles, "1m"))
                  if p.kind == wanted and p.pivot_timestamp > setup["created_at_ms"]
                  and p.confirmed_timestamp <= as_of_ms), None)
    if swing is None:
        return None
    raw_tick = _price_ticks.get(setup["symbol"])
    if raw_tick is None:
        return None
    tick = Decimal(raw_tick)
    if not tick.is_finite() or tick <= 0:
        return None
    long = setup["direction"] == "LONG"
    if long:
        raw = Decimal(str(min(swing.price, setup["ob_low"]))) * Decimal("0.9995")
        stop = float((raw / tick).to_integral_value(rounding=ROUND_FLOOR) * tick)
    else:
        raw = Decimal(str(max(swing.price, setup["ob_high"]))) * Decimal("1.0005")
        stop = float((raw / tick).to_integral_value(rounding=ROUND_CEILING) * tick)
    entry = setup["entry"]
    sign = 1 if long else -1
    if not 0 < stop or sign * (entry - stop) <= 0:
        return None
    # Archived TP2 is an entry invalidation threshold. Live v0.97 exits use
    # the engine's own ladder and the actual fill.
    risk = abs(entry - stop) + 0.0008 * (entry + stop)
    target = entry + sign * risk * 4.0
    return target if target > 0 else None


def _v0965_tp2_reached(db, setup: dict, observed: float, timestamp: int, as_of_ms: int,
                       source: str) -> bool:
    target = _v0965_hypothetical_tp2(setup, as_of_ms)
    if target is None:
        if not setup["preentry_tp2_ambiguous"]:
            db.execute("UPDATE ob_setups SET preentry_tp2_ambiguous=1 WHERE ob_id=?", (setup["ob_id"],))
            setup["preentry_tp2_ambiguous"] = 1
            _record_setup_event(setup["ob_id"], "PREENTRY_TP2_AMBIGUOUS", timestamp,
                                {"as_of_ms": as_of_ms, "reason": "STRUCTURAL_TARGET_UNAVAILABLE"}, connection=db)
        return False
    reached = observed >= target if setup["direction"] == "LONG" else observed <= target
    if reached:
        db.execute("UPDATE ob_setups SET status='CANCELLED_PREENTRY_TP2' WHERE ob_id=?", (setup["ob_id"],))
        _record_setup_event(setup["ob_id"], "PREENTRY_TP2_CANCELLED", timestamp,
                            {"target": target, "observed": observed, "source": source, "as_of_ms": as_of_ms}, connection=db)
    return reached


def _v0965_scan_closed_entry_candles(db, setup: dict, event_time_ms: int) -> bool:
    confirmation = setup["five_min_confirmed_at_ms"]
    cursor = setup["entry_review_cursor_ms"]
    if cursor is None:
        cursor = confirmation - 60_000
    latest_closed = event_time_ms // 60_000 * 60_000 - 60_000
    if cursor >= latest_closed:
        return True
    candles = load_closed_candles_after(setup["symbol"], "1m", event_time_ms, cursor,
                                        limit=500)
    long = setup["direction"] == "LONG"
    edge = setup["ob_high"] if long else setup["ob_low"]
    for row in candles:
        if row.timestamp != cursor + 60_000:
            break
        candle = Candle(row.timestamp, row.open, row.high, row.low, row.close, row.volume)
        close_ms = candle.timestamp + 60_000
        # The extreme belongs to this minute, so use only a target available
        # at its open. A swing confirmed at its close cannot price its wick.
        if _v0965_tp2_reached(db, setup, candle.high if long else candle.low,
                              close_ms, candle.timestamp, "CLOSED_1M_EXTREME"):
            return False
        if _v0965_tp2_reached(db, setup, candle.close, close_ms, close_ms, "CLOSED_1M_CLOSE"):
            return False
        outside = candle.close > edge if long else candle.close < edge
        if outside and setup["breakout_close_ms"] is None:
            direct = _v0965_body_outside(setup["direction"], candle, edge)
            db.execute("""UPDATE ob_setups SET breakout_close_ms=?, retest_direct_entry=?
                        WHERE ob_id=?""", (close_ms, int(direct), setup["ob_id"]))
            setup.update(breakout_close_ms=close_ms, retest_direct_entry=int(direct))
            _record_setup_event(setup["ob_id"], "1M_BREAKOUT_CONFIRMED", close_ms,
                                {"candle_open_ms": candle.timestamp, "close": candle.close,
                                 "direct_entry": direct, "entry_rule_version": 1}, connection=db)
        cursor = candle.timestamp
        db.execute("UPDATE ob_setups SET entry_review_cursor_ms=? WHERE ob_id=?", (cursor, setup["ob_id"]))
    return cursor >= latest_closed


def _process_entry_tick(symbol: str, price: float, timestamp: int) -> int:
    with get_db() as db:
        rows = db.execute("""SELECT * FROM ob_setups WHERE symbol=? AND status='WAITING_1M_RETEST'
            AND five_min_confirmed_at_ms<=? ORDER BY created_at_ms,ob_id""",
            (symbol, timestamp)).fetchall()
    activated = 0
    for row in rows:
        setup = dict(row)
        with get_db() as db:
            expires = setup["expires_at_ms"] or setup["created_at_ms"] + SETUP_TTL_MS
            if (setup["status"] != "WAITING_1M_RETEST" or timestamp >= expires
                    or (setup["entry_last_tick_ms"] is not None and timestamp <= setup["entry_last_tick_ms"])):
                continue
            candles_ready = _v0965_scan_closed_entry_candles(db, setup, timestamp)
            if not candles_ready:
                continue
            db.execute("UPDATE ob_setups SET entry_last_tick_ms=? WHERE ob_id=?", (timestamp, setup["ob_id"]))
            if _v0965_tp2_reached(db, setup, price, timestamp, timestamp // 60_000 * 60_000, "LIVE_TICK"):
                continue
            if setup["breakout_close_ms"] is None:
                continue
            touched = setup["retest_touch_price"]
            if touched is None:
                if not setup["ob_low"] <= price <= setup["ob_high"]:
                    continue
                touch_count = int(setup["touch_count"]) + 1
                db.execute("""UPDATE ob_setups SET touch_count=?,last_touch_at_ms=?,
                           was_inside_ob=1,retest_confirmed_at_ms=?,retest_touch_price=? WHERE ob_id=?""",
                           (touch_count, timestamp, timestamp, price, setup["ob_id"]))
                setup["touch_count"] = touch_count
                quality = max(0.0, float(setup["score"]) - max(0, touch_count - 1) * 20.0)
                _record_setup_event(setup["ob_id"], "OB_RETEST_CONFIRMED", timestamp,
                                    {"touch_count": touch_count, "quality_score": quality,
                                     "source": "LIVE_TICK", "price": price, "entry_rule_version": 1}, connection=db)
                if not setup["retest_direct_entry"]:
                    continue
            elif not setup["retest_direct_entry"]:
                tick_size = _price_ticks.get(symbol)
                if tick_size is None:
                    if not db.execute("""SELECT 1 FROM v093_setup_events
                        WHERE ob_id=? AND event_type='RETEST_TICK_SIZE_UNAVAILABLE'""",
                        (setup["ob_id"],)).fetchone():
                        _record_setup_event(setup["ob_id"], "RETEST_TICK_SIZE_UNAVAILABLE", timestamp, {}, connection=db)
                    continue
                sign = 1 if setup["direction"] == "LONG" else -1
                movement = sign * (Decimal(str(price)) - Decimal(str(touched)))
                tick_size = Decimal(str(tick_size))
                if not tick_size.is_finite() or tick_size <= 0 or movement < tick_size:
                    continue
            elif not setup["ob_low"] <= price <= setup["ob_high"]:
                continue
        activated += int(_activate_setup(setup, timestamp, price))
    return activated


def _load_trade(trade_id: str) -> Trade:
    with get_db() as db:
        row = db.execute("SELECT * FROM v093_trades WHERE trade_id=?", (trade_id,)).fetchone()
    trade = Trade(row["trade_id"], row["symbol"], row["direction"], row["entry_price"],
                  row["margin_usd"], row["leverage"], fee_rate=PAPER_FEE_RATE)
    trade.initial_quantity = row["initial_quantity"]
    trade.remaining_quantity = row["remaining_quantity"]
    trade.stop = row["stop_loss"]
    trade.initial_stop = row["initial_stop"]
    trade.targets = json.loads(row["targets_json"] or "[]")
    trade.target_index = row["target_index"]
    trade.cycle_number = row["cycle_number"]
    trade.cycle_entry_price = row["cycle_entry_price"]
    trade.cycle_pending_since_ms = row["cycle_pending_since_ms"]
    # Backward-compatible migration for active trades created before cycle metadata.
    if trade.initial_stop is not None and trade.cycle_number == 0:
        trade.cycle_number = 1
        trade.cycle_entry_price = trade.entry
    trade.realized_pnl = row["realized_pnl"]
    trade.status = row["status"]
    trade.stop_pending_since = row["stop_pending_since_ms"]
    trade.stop_updates = json.loads(row["stop_updates_json"] or "[]")
    return trade


def _save_trade(trade: Trade, timestamp: int, events: list[dict]) -> None:
    with get_db() as db:
        db.execute("""UPDATE v093_trades SET remaining_quantity=?,initial_stop=?,stop_loss=?,
            targets_json=?,target_index=?,realized_pnl=?,status=?,closed_at_ms=?,
            stop_pending_since_ms=?,stop_updates_json=?,cycle_number=?,cycle_entry_price=?,
            cycle_pending_since_ms=?,
            capacity_released=CASE
                WHEN capacity_released=1 OR ?=1 THEN 1 ELSE 0 END
            WHERE trade_id=?""",
            (trade.remaining_quantity, trade.initial_stop, trade.stop, json.dumps(trade.targets),
             trade.target_index, trade.realized_pnl, trade.status,
             timestamp if trade.status != "ACTIVE" else None, trade.stop_pending_since,
             json.dumps(trade.stop_updates), trade.cycle_number, trade.cycle_entry_price,
             trade.cycle_pending_since_ms,
             1 if any(e.get("type") == "CYCLE_TARGETS_CREATED" for e in events) else 0,
             trade.trade_id))
        for event in events:
            db.execute("""INSERT INTO v093_trade_events(trade_id,event_type,timestamp_ms,price,pnl,details_json)
                VALUES(?,?,?,?,?,?)""",
                (trade.trade_id, event["type"], event.get("timestamp", timestamp),
                 event.get("price"), event.get("pnl"), json.dumps(event, separators=(",", ":"))))
        if trade.stop_updates:
            latest = trade.stop_updates[-1]
            db.execute("UPDATE ob_setups SET initial_stop=?,stop_set_at_ms=?,targets_json=? WHERE trade_id=?",
                       (trade.initial_stop, latest["timestamp"], json.dumps(trade.targets), trade.trade_id))
        if trade.status != "ACTIVE":
            db.execute("UPDATE ob_setups SET status=? WHERE trade_id=?",
                       (trade.status, trade.trade_id))


def _process_corrective_candle(trade, candle):
    def swing_stop(trade, candle_open, level, fill):
        with get_db() as db:
            setup = db.execute("SELECT created_at_ms FROM ob_setups WHERE trade_id=?", (trade.trade_id,)).fetchone()
        if setup is None:
            return None
        candles = _candles_since(trade.symbol, setup["created_at_ms"], candle_open)
        return corrective_v097.confirmed_cycle_stop(
            trade, candles, candle_open + 60_000, level, fill,
            confirmed_pivots, atr, calculate_cycle_stop,
        )

    return corrective_v097.process_candle(trade, candle, swing_stop, TARGET_RR, net_target_prices)


def process_corrective_price_tick(symbol, price, timestamp):
    with get_db() as db:
        rows = db.execute("""SELECT trade_id FROM v093_trades
            WHERE symbol=? AND status='ACTIVE' AND opened_at_ms<=?""", (symbol, timestamp)).fetchall()
        for row in rows:
            trade = _load_trade(row["trade_id"])
            events = corrective_v097.close_on_price(trade, price, timestamp, net_pnl)
            if events:
                _save_trade(trade, timestamp, events)


@contextmanager
def _trade_writer():
    # The Main HTTP process can manually close positions while the feed runs.
    with open(str(database.DB_PATH) + ".trade-lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def process_new_1m_candles(symbols: Iterable[str], server_time: int) -> int:
    with _trade_writer():
        return _process_new_1m_candles(symbols, server_time)


def _process_new_1m_candles(symbols: Iterable[str], server_time: int) -> int:
    expire_unactivated_setups(server_time)
    processed = 0
    with get_db() as db:
        relevant = db.execute("""SELECT symbol FROM ob_setups WHERE status='WAITING_1M_RETEST'
            UNION SELECT symbol FROM v093_trades WHERE status='ACTIVE'""").fetchall()
    active_symbols = [r[0] for r in relevant]
    for symbol in active_symbols:
        cursor = _runtime_cursor(symbol, "1m")
        if cursor is None:
            latest = _candles(symbol, "1m", server_time, 1)
            if latest:
                _save_cursor(symbol, "1m", latest[-1].timestamp)
            continue
        while True:
            raw_batch = load_closed_candles_after(symbol, "1m", server_time, cursor, limit=500)
            batch = [Candle(c.timestamp, c.open, c.high, c.low, c.close, c.volume) for c in raw_batch]
            if not batch:
                break
            # Include the preceding candles for ATR/pivot context, but process
            # only this chronological fresh batch.
            with get_db() as db:
                prior_rows = db.execute("""SELECT timestamp,open,high,low,close,volume FROM candles
                    WHERE symbol=? AND interval='1m' AND timestamp<=? ORDER BY timestamp DESC LIMIT 30""",
                    (symbol, cursor)).fetchall()
            prior_rows.reverse()
            context = [Candle(r["timestamp"],r["open"],r["high"],r["low"],r["close"],r["volume"]) for r in prior_rows]
            analysis_candles = context + batch
            stopped_on_gap = False
            for candle in batch:
                if candle.timestamp != cursor + 60_000:
                    stopped_on_gap = True
                    break
                candle_close_ms = candle.timestamp + 60_000
                with get_db() as db:
                    active_ids = [r[0] for r in db.execute("SELECT trade_id FROM v093_trades WHERE symbol=? AND status='ACTIVE' AND opened_at_ms<=?",
                                                           (symbol, candle.timestamp)).fetchall()]
                for trade_id in active_ids:
                    trade = _load_trade(trade_id)
                    if corrective_v097.uses_corrective_cycles(trade):
                        events = _process_corrective_candle(trade, candle)
                        if events:
                            _save_trade(trade, candle_close_ms, events)
                        processed += 1
                        continue
                    events: list[dict] = []
                    stop_set_on_this_candle = False
                    # After each four-target cycle, wait for a fresh 1m pivot formed
                    # after the cycle completed. Only closed candles up to this close
                    # are used; the confirming candle's close becomes the next cycle base.
                    if trade.cycle_pending_since_ms is not None:
                        with get_db() as db:
                            setup_row = db.execute("SELECT * FROM ob_setups WHERE trade_id=?", (trade_id,)).fetchone()
                        if setup_row:
                            setup = dict(setup_row)
                            cycle_context = _candles_since(symbol, setup["created_at_ms"], candle.timestamp)
                            wanted = "LOW" if setup["direction"] == "LONG" else "HIGH"
                            cycle_start = (trade.cycle_number - 1) * 4
                            tp3_price = trade.targets[cycle_start + 2] if len(trade.targets) >= cycle_start + 3 else None
                            pivots = [p for p in confirmed_pivots(cycle_context, "1m")
                                      if p.kind == wanted
                                      and p.pivot_timestamp >= trade.cycle_pending_since_ms
                                      and p.confirmed_timestamp <= candle_close_ms
                                      and tp3_price is not None
                                      and (p.price < tp3_price if trade.direction == "LONG" else p.price > tp3_price)]
                            for swing in reversed(pivots):
                                average = atr(cycle_context, 14) or swing.atr_at_pivot
                                candidate = calculate_cycle_stop(trade.direction, swing, average)
                                if candidate is None or average <= 0:
                                    continue
                                if abs(candle.close - candidate) > MAX_STOP_DISTANCE_ATR * average:
                                    continue
                                new_targets = trade.start_next_cycle(candle.close, candidate, candle_close_ms, swing)
                                if new_targets:
                                    events.extend([
                                        {"type": "CYCLE_SWING_STOP_SET", "timestamp": candle_close_ms,
                                         "price": candidate, "stop": candidate, "swing_price": swing.price,
                                         "swing_timestamp": swing.pivot_timestamp, "cycle": trade.cycle_number},
                                        {"type": "CYCLE_TARGETS_CREATED", "timestamp": candle_close_ms,
                                         "price": candle.close, "cycle": trade.cycle_number,
                                         "reference_price": candle.close, "risk": abs(candle.close-candidate),
                                         "targets": new_targets, "rr": list(TARGET_RR)},
                                    ])
                                    stop_set_on_this_candle = True
                                    break
                    if trade.stop is None and not stop_set_on_this_candle:
                        with get_db() as db:
                            setup_row = db.execute("SELECT * FROM ob_setups WHERE trade_id=?", (trade_id,)).fetchone()
                        if setup_row:
                            setup = dict(setup_row)
                            stop_context = _candles_since(symbol, setup["created_at_ms"], candle.timestamp)
                            pivots = [p for p in confirmed_pivots(stop_context, "1m")
                                      if p.pivot_timestamp > setup["created_at_ms"] and p.confirmed_timestamp <= candle_close_ms]
                            wanted = "LOW" if trade.direction == "LONG" else "HIGH"
                            swing = next((p for p in reversed(pivots) if p.kind == wanted), None)
                            if swing:
                                average = atr(stop_context, 14) or swing.atr_at_pivot
                                candidate = calculate_initial_stop(trade.direction, swing, _ob_from_row(setup), average)
                                if average > 0 and abs(trade.entry - candidate) > MAX_STOP_DISTANCE_ATR * average:
                                    trade.status = "VOIDED_STOP_TOO_WIDE"
                                    trade.remaining_quantity = 0.0
                                    stop_set_on_this_candle = True
                                    events.append({"type": "TRADE_VOIDED_STOP_TOO_WIDE", "timestamp": candle_close_ms,
                                                  "distance": abs(trade.entry-candidate), "max_atr": MAX_STOP_DISTANCE_ATR})
                                else:
                                    stop = trade.update_stop_after_confirmed_swing(swing, _ob_from_row(setup), average)
                                    if stop is not None:
                                        stop_set_on_this_candle = swing.confirmed_timestamp > candle.timestamp
                                        events.append({"type": "INITIAL_STOP_SET", "timestamp": swing.confirmed_timestamp,
                                                      "stop": stop, "reason": "confirmed_2_right_candles"})
                    if not stop_set_on_this_candle:
                        events.extend(trade.process_candle(candle))
                    if events:
                        _save_trade(trade, candle_close_ms, events)
                    processed += 1
                cursor = candle.timestamp
                _save_cursor(symbol, "1m", cursor)
            if stopped_on_gap:
                break
            if len(batch) < 500:
                break
    return processed


def _serialize_setup_rows(rows) -> list[dict]:
    result = []
    for r in rows:
        d = dict(r)
        d.pop("leverage", None)
        d["score_parts"] = json.loads(d.pop("score_json") or "{}")
        d["quality_score"] = max(
            0.0, float(d["score"]) - max(0, int(d["touch_count"] or 0) - 1) * 20.0
        )
        d["targets"] = json.loads(d.pop("targets_json") or "[]")
        d["total_score"] = d["score"] + d["direction_score"] if d.get("direction_score") is not None else None
        with get_db() as db:
            current_price = db.execute("SELECT close FROM candles WHERE symbol=? AND interval='1m' "
                                       "ORDER BY timestamp DESC LIMIT 1", (d["symbol"],)).fetchone()
        d["current_price"] = current_price[0] if current_price else None
        result.append(d)
    return result


def list_v093_setups() -> list[dict]:
    """Current Signals page: pending setups and active setup-linked trades only."""
    with get_db() as db:
        rows = db.execute(
            """SELECT * FROM ob_setups
               WHERE status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST','ACTIVE')
               ORDER BY created_at_ms DESC"""
        ).fetchall()
    return _serialize_setup_rows(rows)


def list_v093_setup_history() -> list[dict]:
    """Archived setup outcomes, including expired setups, retained for audit."""
    with get_db() as db:
        rows = db.execute(
            """SELECT * FROM ob_setups
               WHERE status NOT IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST','ACTIVE')
               ORDER BY created_at_ms DESC"""
        ).fetchall()
    result = _serialize_setup_rows(rows)
    for item in result:
        with get_db() as db:
            events = db.execute(
                """SELECT event_type,timestamp_ms,details_json FROM v093_setup_events
                   WHERE ob_id=? ORDER BY id""", (item["ob_id"],)
            ).fetchall()
        item["events"] = [
            {"event_type": e["event_type"], "timestamp_ms": e["timestamp_ms"],
             "details": json.loads(e["details_json"] or "{}")}
            for e in events
        ]
    return result


def _trade_fee_details(trade):
    quantity = trade["initial_quantity"]
    if trade["status"] == "VOIDED_STOP_TOO_WIDE":
        return dict(gross_realized_pnl=0, entry_fee=0, exit_fees=0, total_fees=0, net_realized_pnl=0)
    entry_fee = quantity * trade["entry_price"] * PAPER_FEE_RATE
    remaining, exit_fees = quantity, 0.0
    for event in trade["events"]:
        if event["pnl"] is None or event["price"] is None:
            continue
        kind = event["event_type"]
        if kind.startswith("TP") and kind[2:].isdigit():
            closed = event["details"].get("closed_quantity")
            fill = remaining / 2 if closed is None else remaining - (quantity - closed)
        elif kind in {"STOP_LOSS", "EMERGENCY_STOP", "MANUAL_CLOSE", "HARD_LOSS", "FALLBACK_STOP_TOUCH"}:
            fill = remaining
        else:
            continue
        exit_fees += fill * event["price"] * PAPER_FEE_RATE
        remaining -= fill
    if not isclose(remaining, trade["remaining_quantity"], abs_tol=1e-10):
        return dict(gross_realized_pnl=None, entry_fee=entry_fee, exit_fees=None,
                    total_fees=None, net_realized_pnl=trade["realized_pnl"])
    realized = trade["realized_pnl"]
    gross = realized + exit_fees + (quantity - remaining) * trade["entry_price"] * PAPER_FEE_RATE
    return dict(gross_realized_pnl=gross, entry_fee=entry_fee, exit_fees=exit_fees,
                total_fees=entry_fee + exit_fees, net_realized_pnl=realized)


def list_v093_trades(status: str | None = None) -> list[dict]:
    with get_db() as db:
        if status:
            rows = db.execute("SELECT * FROM v093_trades WHERE status=? ORDER BY opened_at_ms DESC", (status,)).fetchall()
        else:
            rows = db.execute("SELECT * FROM v093_trades ORDER BY opened_at_ms DESC").fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d.pop("leverage", None)  # fixed internally; not exposed in the trade UI/API
        d["targets"] = json.loads(d.pop("targets_json") or "[]")
        d["stop_updates"] = json.loads(d.pop("stop_updates_json") or "[]")
        d["btc_sma_snapshot"] = json.loads(d.pop("btc_sma_snapshot_json") or "{}")
        with get_db() as db:
            ev = db.execute("SELECT event_type,timestamp_ms,price,pnl,details_json FROM v093_trade_events WHERE trade_id=? ORDER BY id",
                            (d["trade_id"],)).fetchall()
            latest = db.execute("SELECT close,timestamp FROM candles WHERE symbol=? AND interval='1m' ORDER BY timestamp DESC LIMIT 1",
                                (d["symbol"],)).fetchone()
            setup = db.execute("SELECT score,score_json,direction_score FROM ob_setups WHERE ob_id=?", (d["ob_id"],)).fetchone()
        if setup:
            d["ob_score"] = setup["score"]
            d["ob_score_breakdown"] = json.loads(setup["score_json"] or "{}")
            d["direction_score"] = setup["direction_score"]
            d["total_score"] = setup["score"] + setup["direction_score"] if setup["direction_score"] is not None else None
        d["events"] = [dict(e, details={k:v for k,v in json.loads(e["details_json"] or "{}").items() if k != "leverage"}) for e in ev]
        d.update(_trade_fee_details(d))
        d["current_price"] = float(latest["close"]) if latest else None
        d["current_price_timestamp"] = int(latest["timestamp"]) if latest else None
        if d["current_price"] is not None and d["status"] == "ACTIVE":
            d["unrealized_pnl"] = net_pnl(
                d["entry_price"], d["current_price"], d["direction"], d["remaining_quantity"],
                PAPER_FEE_RATE,
            )
        else:
            d["unrealized_pnl"] = 0.0
        result.append(d)
    return result


def close_v093_trade(trade_id: str, exit_price: float, timestamp_ms: int) -> dict:
    with _trade_writer():
        return _close_v093_trade(trade_id, exit_price, timestamp_ms)


def _close_v093_trade(trade_id: str, exit_price: float, timestamp_ms: int) -> dict:
    trade = _load_trade(trade_id)
    if trade.status != "ACTIVE" or not isfinite(exit_price) or exit_price <= 0:
        raise ValueError("Trade is not active or exit price is invalid")
    pnl = trade._close_fraction(1.0, exit_price)
    trade.status = "CLOSED"
    event = {"type": "MANUAL_CLOSE", "timestamp": timestamp_ms, "price": exit_price, "pnl": pnl}
    _save_trade(trade, timestamp_ms, [event])
    return {"trade_id": trade_id, "status": trade.status, "realized_pnl": trade.realized_pnl}
