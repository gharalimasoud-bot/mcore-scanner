"""Persistence and live-candle orchestration for M-CORE v0.93 OB Hybrid."""
from __future__ import annotations

import json
import uuid
import time
import logging
from math import isclose, isfinite
from typing import Iterable

from contextlib import contextmanager
from contextvars import ContextVar

from app.core.database import get_db as _base_get_db
from app.signals.evaluation_repository import SIGNAL_TTL_MS, get_evaluation_for_source
from app.market.candle_repository import load_closed_candles, load_closed_candles_after
from app.strategy.native_mode import NATIVE
logger = logging.getLogger(__name__)


# Only signal the UI after the outer transaction commits successfully.
history_listener = None

# Nested service database operations share the outer transaction.
_active_db_transaction: ContextVar[dict | None] = ContextVar(
    "v093_active_db_transaction", default=None
)


@contextmanager
def get_db():
    state = _active_db_transaction.get()

    if state is not None:
        try:
            yield state["db"]
        except BaseException:
            state["rollback_only"] = True
            raise
        return

    with _base_get_db() as db:
        state = {"db": db, "rollback_only": False}
        token = _active_db_transaction.set(state)
        try:
            yield db
            if state["rollback_only"]:
                raise RuntimeError(
                    "Nested database operation failed; transaction marked rollback-only"
                )
        finally:
            _active_db_transaction.reset(token)
    if state.get("closed") and history_listener is not None:
        try:
            history_listener()
        except Exception:
            logger.exception("History refresh notification failed")



from app.trading import cyclic_exits, recovery
from app.strategy.ob_hybrid import (
    Candle, OrderBlock, Trade, Swing, build_hybrid_ob, atr, confirmed_pivots,
    ob_invalidated, calculate_cycle_stop,
    LEVERAGE,
)

INITIAL_EQUITY = 1000.0
from app.trading.paper_risk import (
    BTC_SYMBOL, FEE_RATE, MARGIN_FRACTION, MAX_MARGIN_FRACTION, MAX_POSITIONS, btc_intervals, slot_allocation,
)
MAX_OPEN_TRADES = MAX_POSITIONS
SETUP_TTL_MS = SIGNAL_TTL_MS
BASE_STRATEGY_REVISION = "v0.980" if NATIVE else "v0.971"
STRATEGY_REVISION = "v0.982-native-main" if NATIVE else "v0.971-bos-retest-live-entry-hard-loss-reweighted-sl05-recovery"
HARD_LOSS_MARGIN_FRACTION = 0.25
QUOTE_MAX_AGE_MS = 30_000
SIGNAL_MIN_OB_SCORE = 60.0
SIGNAL_MIN_TOTAL_SCORE = 100.0
SIGNAL_MIN_DIRECTION_SCORE = 60.0


MIN_INITIAL_STOP_FRACTION = 0.005
RECONSTRUCTED_EQUITY_CUTOFF_KEY = "reconstructed_equity_through_ms"


def initial_stop_distance(entry, stop, direction):
    """Return the fractional distance for a finite stop on the protective side."""
    if entry is None or stop is None or not isfinite(entry) or not isfinite(stop):
        return None
    if entry <= 0 or stop <= 0:
        return None
    if not ((direction == "LONG" and stop < entry) or (direction == "SHORT" and stop > entry)):
        return None
    return abs(entry - stop) / entry


def initial_stop_meets_minimum(distance):
    # Allow only arithmetic noise around the inclusive boundary.
    return distance is not None and (distance >= MIN_INITIAL_STOP_FRACTION
        or isclose(distance, MIN_INITIAL_STOP_FRACTION, rel_tol=0, abs_tol=1e-15))


def signal_score_gate(ob_score: float | None, direction_score: float | None) -> tuple[bool, str | None]:
    """Apply the inclusive raw OB, direction, and combined score floors."""
    if ob_score is None or direction_score is None:
        return False, "SCORE_MISSING"
    try:
        ob_value = float(ob_score)
        direction_value = float(direction_score)
    except (TypeError, ValueError):
        return False, "SCORE_INVALID"
    if not (0.0 <= ob_value <= 100.0 and 0.0 <= direction_value <= 100.0):
        return False, "SCORE_INVALID"
    if ob_value < SIGNAL_MIN_OB_SCORE:
        return False, f"OB_SCORE_BELOW_{SIGNAL_MIN_OB_SCORE:g}"
    if direction_value < SIGNAL_MIN_DIRECTION_SCORE:
        return False, f"DIRECTION_SCORE_BELOW_{SIGNAL_MIN_DIRECTION_SCORE:g}"
    if (ob_value + direction_value <= SIGNAL_MIN_TOTAL_SCORE if NATIVE else ob_value + direction_value < SIGNAL_MIN_TOTAL_SCORE):
        return False, "TOTAL_SCORE_BELOW_100"
    return True, None


def _candles(symbol: str, timeframe: str, server_time: int, limit: int = 250) -> list[Candle]:
    raw = load_closed_candles(symbol, timeframe, server_time, limit=limit)
    return [Candle(c.timestamp, c.open, c.high, c.low, c.close, c.volume) for c in raw]


def init_v093_schema() -> None:
    with get_db() as db:
        db.execute("CREATE TABLE IF NOT EXISTS trading_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute(
            "INSERT OR IGNORE INTO trading_meta VALUES ('activated_at_ms',?)",
            (str(time.time_ns() // 1_000_000),),
        )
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
            retest_confirmed_at_ms INTEGER,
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
            entry_ob_score REAL NOT NULL DEFAULT 0,
            direction_score REAL,
            direction_score_json TEXT NOT NULL DEFAULT '{}'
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
        CREATE INDEX IF NOT EXISTS idx_ob_setups_created ON ob_setups(created_at_ms);
        CREATE TABLE IF NOT EXISTS v093_setup_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ob_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            timestamp_ms INTEGER NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_v093_setup_events_ob ON v093_setup_events(ob_id);
        """)
        trade_columns = {r["name"] for r in db.execute("PRAGMA table_info(v093_trades)").fetchall()}
        for name, declaration in (
            ("recovery_activated_at_ms", "INTEGER"),
            ("capacity_released", "INTEGER NOT NULL DEFAULT 0"),
            ("cycle_number", "INTEGER NOT NULL DEFAULT 1"),
            ("cycle_entry_price", "REAL"),
            ("cycle_pending_since_ms", "INTEGER"),
            ("exit_fees", "REAL NOT NULL DEFAULT 0"),
            ("btc_sma_snapshot_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("entry_ob_score", "REAL NOT NULL DEFAULT 0"),
            ("direction_score", "REAL"),
            ("direction_score_json", "TEXT NOT NULL DEFAULT '{}'"),
        ):
            if name not in trade_columns:
                db.execute(f"ALTER TABLE v093_trades ADD COLUMN {name} {declaration}")
        columns = {r["name"] for r in db.execute("PRAGMA table_info(ob_setups)").fetchall()}
        if "retest_confirmed_at_ms" not in columns:
            db.execute("ALTER TABLE ob_setups ADD COLUMN retest_confirmed_at_ms INTEGER")
        if "expires_at_ms" not in columns:
            db.execute("ALTER TABLE ob_setups ADD COLUMN expires_at_ms INTEGER")
        if "direction_score" not in columns:
            db.execute("ALTER TABLE ob_setups ADD COLUMN direction_score REAL")
        if "direction_score_json" not in columns:
            db.execute("ALTER TABLE ob_setups ADD COLUMN direction_score_json TEXT NOT NULL DEFAULT '{}'")
        db.execute("""UPDATE ob_setups SET expires_at_ms=created_at_ms+?
                   WHERE status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')
                     AND expires_at_ms IS NOT created_at_ms+?""",
                   (SETUP_TTL_MS, SETUP_TTL_MS))

        revision_row = db.execute(
            "SELECT value FROM trading_meta WHERE key='strategy_revision'"
        ).fetchone()
        if revision_row is None or revision_row["value"] != BASE_STRATEGY_REVISION:
            # Retire pending setups from the previous 1H-primary strategy.
            # Existing ACTIVE trades are deliberately left untouched.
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
                       VALUES(?,'STRATEGY_REPLACED',?,'{"previous":"1h_primary","current":"5m_primary"}')""",
                    [(ob_id, int(time.time() * 1000)) for ob_id in legacy_ids],
                )
            db.execute(
                "INSERT OR REPLACE INTO trading_meta(key,value) VALUES('strategy_revision',?)",
                (BASE_STRATEGY_REVISION,),
            )
        # Score-only revisions keep pending setups for the normal entry recheck.
        # Keep the original account activation and the legacy migration flag intact.
        db.execute(
            "INSERT OR IGNORE INTO trading_meta(key,value) VALUES(?,?)",
            (f"activated_at_ms:{STRATEGY_REVISION}", str(time.time_ns() // 1_000_000)),
        )
        # v0.93 is fixed at 10x. Old UI leverage controls are not authoritative.
        db.execute("INSERT OR REPLACE INTO system_state(key,value) VALUES('leverage',?)", ('5' if NATIVE else '10',))
        db.execute("INSERT OR REPLACE INTO trading_meta(key,value) VALUES('leverage',?)", ('5' if NATIVE else '10',))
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
    """Persist one whole-account equity point per UTC hour."""
    timestamp_ms = int(timestamp_ms) // 3_600_000 * 3_600_000
    with get_db() as db:
        cutoff = db.execute("SELECT value FROM trading_meta WHERE key=?", (RECONSTRUCTED_EQUITY_CUTOFF_KEY,)).fetchone()
        if cutoff and timestamp_ms <= int(cutoff[0]):
            return False
        last = db.execute(
            "SELECT timestamp_ms FROM v093_equity_snapshots ORDER BY timestamp_ms DESC LIMIT 1"
        ).fetchone()
        if last and timestamp_ms - int(last[0]) < 3_600_000:
            return False

    initial, realized, unrealized = account_values()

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
        if last and timestamp_ms - int(last[0]) < 3_600_000:
            return False

        db.execute("""
            INSERT OR IGNORE INTO v093_equity_snapshots
            (timestamp_ms,initial_equity_usd,equity_usd,realized_pnl_usd,
             unrealized_pnl_usd,change_percent)
            VALUES(?,?,?,?,?,?)
        """, (timestamp_ms, initial, equity, realized, unrealized, change))
    return True


def record_native_live_equity(timestamp_ms: int | None = None) -> bool:
    """Update only the current UTC hour. Previous hourly points are immutable.

    Production calls use the clock before and after the sample, so a sample
    spanning an hour boundary is discarded instead of mislabelled.
    """
    sampled_at = time.time_ns() // 1_000_000 if timestamp_ms is None else timestamp_ms
    bucket = sampled_at // 3_600_000 * 3_600_000
    with get_db() as db:
        initial, realized, unrealized = account_values()
        equity = initial + realized + unrealized
        if initial <= 0 or not all(isfinite(x) for x in (initial,realized,unrealized,equity)):
            return False
        cutoff = db.execute("SELECT value FROM trading_meta WHERE key=?", (RECONSTRUCTED_EQUITY_CUTOFF_KEY,)).fetchone()
        if cutoff and bucket <= int(cutoff[0]):
            return False
        last = db.execute("SELECT timestamp_ms FROM v093_equity_snapshots ORDER BY timestamp_ms DESC LIMIT 1").fetchone()
        if last and bucket < int(last[0]):
            return False
        if timestamp_ms is None and time.time_ns() // 1_000_000 // 3_600_000 * 3_600_000 != bucket:
            return False
        change = (equity/initial-1)*100
        cursor = db.execute("""
            INSERT INTO v093_equity_snapshots
            (timestamp_ms,initial_equity_usd,equity_usd,realized_pnl_usd,unrealized_pnl_usd,change_percent)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT(timestamp_ms) DO UPDATE SET
                initial_equity_usd=excluded.initial_equity_usd,
                equity_usd=excluded.equity_usd,
                realized_pnl_usd=excluded.realized_pnl_usd,
                unrealized_pnl_usd=excluded.unrealized_pnl_usd,
                change_percent=excluded.change_percent
            WHERE v093_equity_snapshots.realized_pnl_usd!=excluded.realized_pnl_usd
               OR v093_equity_snapshots.unrealized_pnl_usd!=excluded.unrealized_pnl_usd
               OR v093_equity_snapshots.initial_equity_usd!=excluded.initial_equity_usd
        """,(bucket,initial,equity,realized,unrealized,change))
        return cursor.rowcount>0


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
        rows = db.execute(
            """SELECT requested.value AS symbol,
                (SELECT timestamp FROM candles WHERE symbol=requested.value AND interval='5m'
                 AND timestamp<=? ORDER BY timestamp DESC LIMIT 1) AS ts
                FROM json_each(?) requested""",
            (latest_closed, json.dumps(symbols)),
        ).fetchall()
        existing = {r[0] for r in db.execute(
            "SELECT symbol FROM v093_runtime_cursor WHERE interval='5m'"
        ).fetchall()}
        db.executemany(
            "INSERT OR IGNORE INTO v093_runtime_cursor(symbol,interval,last_timestamp) VALUES(?,'5m',?)",
            [(r["symbol"], int(r["ts"])) for r in rows
             if r["symbol"] not in existing and r["ts"] is not None],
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


def _record_setup_event(ob_id: str, event_type: str, timestamp: int, details: dict | None = None) -> None:
    with get_db() as db:
        db.execute("INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json) VALUES(?,?,?,?)",
                  (ob_id, event_type, timestamp, json.dumps(details or {}, separators=(",", ":"))))


def _process_new_5m_bos_impl(symbols: Iterable[str], server_time: int) -> int:
    """Create OB setups only from newly closed 5m candles of Watchlist symbols."""
    symbols = list(dict.fromkeys(symbols))
    if not symbols:
        return 0
    duration_5m, duration_15m, duration_1h = 300_000, 900_000, 3_600_000
    latest_closed = ((server_time // duration_5m) * duration_5m) - duration_5m
    marks = ",".join("?" for _ in symbols)
    with get_db() as db:
        latest_rows = db.execute(
            """SELECT requested.value AS symbol,
                (SELECT timestamp FROM candles WHERE symbol=requested.value AND interval='5m'
                 AND timestamp<=? ORDER BY timestamp DESC LIMIT 1) AS ts
                FROM json_each(?) requested""",
            (latest_closed, json.dumps(symbols)),
        ).fetchall()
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

    with get_db() as db:
        cutoff = db.execute("SELECT value FROM trading_meta WHERE key='paper_live_since_ms'").fetchone()
    live_since = int(cutoff[0]) if cutoff else 0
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
            _save_cursor(symbol, "5m", candle.timestamp)
            expected += duration_5m
            if close_time <= live_since:
                continue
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
            if ob is None or ob.created_at + SETUP_TTL_MS <= server_time:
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
            direction_score_breakdown = {}
            if direction_evaluation is not None:
                score_key = "long_score" if ob.direction == "LONG" else "short_score"
                breakdown_key = "long_breakdown" if ob.direction == "LONG" else "short_breakdown"
                direction_score = direction_evaluation.get(score_key)
                direction_score_breakdown = direction_evaluation.get(breakdown_key) or {}

            score_qualified, score_rejection_reason = signal_score_gate(
                ob.score, direction_score
            )
            setup_status = (
                "WAITING_1M_RETEST" if score_qualified else "REJECTED_SCORE"
            )
            with get_db() as db:
                existing = db.execute(
                    "SELECT status FROM ob_setups WHERE ob_id=?", (ob.ob_id,)
                ).fetchone()
                if existing:
                    continue
                db.execute(
                    """INSERT INTO ob_setups(
                        ob_id,symbol,direction,ob_high,ob_low,entry,score,score_json,
                        created_at_ms,expires_at_ms,bos_swing_price,status,leverage,last_5m_processed_ms,five_min_confirmed_at_ms,direction_score,direction_score_json)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (ob.ob_id, ob.symbol, ob.direction, ob.high, ob.low, ob.entry,
                     ob.score, json.dumps(ob.score_parts), ob.created_at,
                     ob.created_at + SETUP_TTL_MS, ob.bos_swing_price,
                     setup_status, LEVERAGE, candle.timestamp, close_time, direction_score, json.dumps(direction_score_breakdown)),
                )
            if not score_qualified:
                _record_setup_event(
                    ob.ob_id, "SCORE_GATE_REJECTED", ob.created_at,
                    {"reason": score_rejection_reason,
                     "ob_score": ob.score,
                     "direction_score": direction_score,
                     "total_score": (float(ob.score) + float(direction_score))
                         if direction_score is not None else None,
                     "required_total_score": SIGNAL_MIN_TOTAL_SCORE,
                     "required_direction_score": SIGNAL_MIN_DIRECTION_SCORE,
                     "required_ob_score": SIGNAL_MIN_OB_SCORE},
                )
                continue
            # Preserve an existing shared 1m cursor. A new setup must never
            # move it forward past candles that an active trade/retest needs.
            cursor_1m = _runtime_cursor(symbol, "1m")
            if cursor_1m is None:
                with get_db() as db:
                    has_1m_consumer = db.execute(
                        """SELECT 1
                           WHERE EXISTS (
                               SELECT 1 FROM v093_trades
                               WHERE symbol=? AND status='ACTIVE'
                           )
                           OR EXISTS (
                               SELECT 1 FROM ob_setups
                               WHERE symbol=? AND status='WAITING_1M_RETEST' AND ob_id<>?
                           )
                           LIMIT 1""",
                        (symbol, symbol, ob.ob_id),
                    ).fetchone()

                if has_1m_consumer:
                    logger.error(
                        "v0.93 1m cursor not initialized: active consumer exists | %s",
                        symbol,
                    )
                else:
                    _save_cursor(symbol, "1m", close_time - 60_000)
            _record_setup_event(
                ob.ob_id, "OB_CREATED", ob.created_at,
                {"primary_timeframe": "5m", "score": ob.score,
                 "parts": ob.score_parts, "high": ob.high, "low": ob.low,
                 "entry": ob.entry, "expires_at_ms": ob.created_at + SETUP_TTL_MS,
                 "direction": ob.direction,
                 "direction_score": direction_score,
                 "direction_score_breakdown": direction_score_breakdown,
                 "direction_source_timestamp": direction_source_timestamp},
            )
            created += 1
    return created


def expire_unactivated_setups(server_time: int) -> int:
    """Delete expired unexecuted setups and their events in one transaction."""
    cutoff = int(server_time) - SETUP_TTL_MS
    expired = """
        SELECT s.ob_id FROM ob_setups s
        WHERE s.created_at_ms<=?
          AND NOT EXISTS (
              SELECT 1 FROM v093_trades t WHERE t.ob_id=s.ob_id
          )
    """
    with get_db() as db:
        if NATIVE:
            from app.trading.native_retirement import retire
            retire(db, [r[0] for r in db.execute(expired, (cutoff,))])
        db.execute(f"DELETE FROM v093_setup_events WHERE ob_id IN ({expired})", (cutoff,))
        return db.execute(f"DELETE FROM ob_setups WHERE ob_id IN ({expired})", (cutoff,)).rowcount


def _load_waiting_setups(statuses: tuple[str, ...]) -> list[dict]:
    marks = ",".join("?" for _ in statuses)
    with get_db() as db:
        rows = db.execute(f"SELECT * FROM ob_setups WHERE status IN ({marks}) ORDER BY created_at_ms",
                          statuses).fetchall()
    return [dict(r) for r in rows]


def _process_new_5m_candles_impl(
    symbols: Iterable[str], server_time: int,
    blocked_symbols: Iterable[str] | None = None,
) -> int:
    expire_unactivated_setups(server_time)
    statuses = ("WAITING_5M_CONFIRMATION", "WAITING_1M_RETEST")
    all_setups = _load_waiting_setups(statuses)
    blocked = set(blocked_symbols or ())
    for setup in all_setups:
        if setup["symbol"] in blocked:
            continue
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
                ob = _ob_from_row(setup)
                if ob_invalidated(ob, c):
                    _set_setup_status(setup["ob_id"], "INVALIDATED")
                    _record_setup_event(setup["ob_id"], "OB_INVALIDATED", c.timestamp + 300_000,
                                        {"close": c.close})
                    stopped_on_gap = True
                    break

                with get_db() as db:
                    db.execute(
                        "UPDATE ob_setups SET last_5m_processed_ms=? WHERE ob_id=?",
                        (c.timestamp, setup["ob_id"]),
                    )
                setup["last_5m_processed_ms"] = c.timestamp

            if stopped_on_gap:
                break
            if len(batch) < 500:
                break
    return 0


def _ob_from_row(row: dict) -> OrderBlock:
    return OrderBlock(row["ob_id"], row["symbol"], row["direction"], row["ob_high"],
                      row["ob_low"], row["created_at_ms"], row["bos_swing_price"],
                      row["score"], json.loads(row["score_json"]), row["touch_count"],
                      row["status"] == "INVALIDATED", row["five_min_confirmed_at_ms"],
                      row["entry"])


def _set_setup_status(ob_id: str, status: str) -> None:
    with get_db() as db:
        db.execute("UPDATE ob_setups SET status=? WHERE ob_id=?", (status, ob_id))


def account_values() -> tuple[float, float, float]:
    """Paper equity = initial equity + realized + mark-to-market unrealized PnL."""
    with get_db() as db:
        row = db.execute("SELECT value FROM trading_meta WHERE key='initial_equity'").fetchone()
        initial = float(row[0]) if row else INITIAL_EQUITY
        realized = float(db.execute("SELECT COALESCE(SUM(realized_pnl),0) FROM v093_trades").fetchone()[0])
        if not NATIVE:
            active = db.execute("""SELECT t.symbol,t.direction,t.entry_price,t.remaining_quantity,
                COALESCE(m.last_price,c.close,t.entry_price) AS mark_price
                FROM v093_trades t
                LEFT JOIN market_tickers m ON m.symbol=t.symbol AND m.price_received_at_ms>=?
                LEFT JOIN candles c ON c.symbol=t.symbol AND c.interval='1m'
                    AND c.timestamp=(SELECT MAX(c2.timestamp) FROM candles c2 WHERE c2.symbol=t.symbol AND c2.interval='1m')
                WHERE t.status='ACTIVE'""", (int(time.time()*1000)-30_000,)).fetchall()
    if NATIVE:
        with get_db() as db:
            active = db.execute("""SELECT t.symbol,t.direction,t.entry_price,t.remaining_quantity,
                COALESCE(CASE WHEN t.direction='LONG' THEN m.bid ELSE m.ask END,t.entry_price) AS mark_price
                FROM v093_trades t LEFT JOIN market_tickers m ON m.symbol=t.symbol WHERE t.status='ACTIVE'""").fetchall()
    unrealized = 0.0
    for trade in active:
        if trade["mark_price"] is None:
            continue
        sign = 1.0 if trade["direction"] == "LONG" else -1.0
        unrealized += ((float(trade["mark_price"]) - float(trade["entry_price"])) * sign - (float(trade["mark_price"])*FEE_RATE if NATIVE else 0)) * float(trade["remaining_quantity"])
    return initial, realized, unrealized


def btc_snapshot(db, timestamp_ms: int) -> dict:
    def ticker(symbol, as_of_ms):
        row = db.execute(
            "SELECT last_price FROM market_tickers WHERE symbol=? AND price_received_at_ms BETWEEN ? AND ?",
            (symbol, as_of_ms - 30_000, as_of_ms),
        ).fetchone()
        return row[0] if row and row[0] and row[0] > 0 else None

    intervals = btc_intervals(db, timestamp_ms, ticker)
    return dict(slot_allocation(intervals), intervals=intervals)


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


def _activate_setup(setup: dict, activation_at_ms: int) -> bool:
    score_qualified, score_rejection_reason = signal_score_gate(
        setup.get("score"), setup.get("direction_score")
    )
    if not score_qualified:
        _set_setup_status(setup["ob_id"], "REJECTED_SCORE")
        _record_setup_event(
            setup["ob_id"], "SCORE_GATE_REJECTED_AT_ENTRY", activation_at_ms,
            {"reason": score_rejection_reason,
             "ob_score": setup.get("score"),
             "direction_score": setup.get("direction_score"),
             "total_score": (float(setup["score"]) + float(setup["direction_score"]))
                 if setup.get("direction_score") is not None else None,
             "required_total_score": SIGNAL_MIN_TOTAL_SCORE,
             "required_direction_score": SIGNAL_MIN_DIRECTION_SCORE,
             "required_ob_score": SIGNAL_MIN_OB_SCORE},
        )
        setup["_rejected"] = True
        return False
    entry_ob_score = max(
        0.0,
        float(setup["score"]) - max(0, int(setup.get("touch_count") or 0) - 1) * 20.0
    )
    with get_db() as db:
        active = db.execute(
            "SELECT symbol,direction,margin_usd,capacity_released FROM v093_trades WHERE status='ACTIVE'"
        ).fetchall()
        slots = btc_snapshot(db, activation_at_ms)
    used = [row for row in active if not row["capacity_released"]]
    if len(used) >= MAX_OPEN_TRADES or sum(row["direction"] == setup["direction"] for row in used) >= slots[setup["direction"].lower() + "_slots"]:
        return False
    if any(row["symbol"] == setup["symbol"] for row in active):
        return False
    equity = sum(account_values())
    margin = equity * MARGIN_FRACTION
    reserved = sum(row["margin_usd"] for row in active) + margin
    limit = equity * MAX_MARGIN_FRACTION
    if margin <= 0 or (reserved > limit and not isclose(reserved, limit, rel_tol=0, abs_tol=1e-10)):
        return False
    trade_id = uuid.uuid4().hex
    trade = Trade(trade_id, setup["symbol"], setup["direction"], setup["entry"], margin, LEVERAGE)
    trade.stop_pending_since = activation_at_ms

    with get_db() as db:
        db.execute("""INSERT INTO v093_trades(
            trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,
            initial_quantity,remaining_quantity,initial_stop,stop_loss,targets_json,
            target_index,realized_pnl,status,opened_at_ms,stop_pending_since_ms,stop_updates_json,
            entry_ob_score,direction_score,direction_score_json,btc_sma_snapshot_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (trade.trade_id, setup["ob_id"], setup["symbol"], setup["direction"],
             trade.entry, margin, LEVERAGE, trade.initial_quantity, trade.remaining_quantity,
             trade.initial_stop, trade.stop, json.dumps(trade.targets), trade.target_index,
             -trade.entry * trade.initial_quantity * FEE_RATE, "ACTIVE", activation_at_ms, trade.stop_pending_since,
             json.dumps(trade.stop_updates), entry_ob_score, setup.get("direction_score"), setup.get("direction_score_json") or "{}", json.dumps(slots)))
        db.execute("""UPDATE ob_setups SET status='ACTIVE',entry_activated_at_ms=?,margin_usd=?,trade_id=?,
                    initial_stop=?,stop_set_at_ms=?,stop_pending_since_ms=?,targets_json=? WHERE ob_id=?""",
                   (activation_at_ms, margin, trade_id, trade.stop,
                    trade.stop_updates[-1]["timestamp"] if trade.stop_updates else None,
                    trade.stop_pending_since, json.dumps(trade.targets), setup["ob_id"]))
    _record_setup_event(setup["ob_id"], "TRADE_ACTIVATED", activation_at_ms,
                        {"trade_id": trade_id, "margin_usd": margin,
                         "entry_ob_score": entry_ob_score,
                         "stop_pending": trade.stop is None})
    return True


def _load_trade(trade_id: str) -> Trade:
    with get_db() as db:
        row = db.execute("SELECT * FROM v093_trades WHERE trade_id=?", (trade_id,)).fetchone()
        effective = db.execute("""SELECT max(timestamp_ms) FROM v093_setup_events
            WHERE ob_id=? AND event_type='HYBRID_TARGETS_UPDATED'""",(row["ob_id"],)).fetchone()[0]
    trade = Trade(row["trade_id"], row["symbol"], row["direction"], row["entry_price"],
                  row["margin_usd"], row["leverage"])
    trade.initial_quantity = row["initial_quantity"]
    trade.remaining_quantity = row["remaining_quantity"]
    trade.stop = row["stop_loss"]
    trade.initial_stop = row["initial_stop"]
    trade.targets = json.loads(row["targets_json"] or "[]")
    trade.target_index = row["target_index"]
    trade.targets_effective_after_ms = effective or 0
    trade.cycle_number = row["cycle_number"]
    trade.cycle_entry_price = row["cycle_entry_price"] if row["cycle_entry_price"] is not None else trade.entry
    trade.cycle_pending_since_ms = row["cycle_pending_since_ms"]
    trade.realized_pnl = row["realized_pnl"]
    trade.exit_fees = row["exit_fees"]
    trade.status = row["status"]
    trade.recovery_activated_at_ms = row["recovery_activated_at_ms"]
    trade.stop_pending_since = row["stop_pending_since_ms"]
    trade.stop_updates = json.loads(row["stop_updates_json"] or "[]")
    return trade


def native_capacity_released(direction, entry, stop, target_index):
    """Release only after TP1 and a protective fee-adjusted break-even stop."""
    if not target_index or stop is None or entry is None or direction not in ("LONG", "SHORT"):
        return False
    sign = 1 if direction == "LONG" else -1
    be = entry * (sign + FEE_RATE) / (sign - FEE_RATE)
    return sign * (stop - be) >= 0 or isclose(stop, be, rel_tol=1e-12, abs_tol=0)


def remaining_margin_usd(row):
    """Original reserved margin proportional to unclosed entry quantity."""
    initial = float(row["initial_quantity"] or 0)
    if row["status"] != "ACTIVE" or initial <= 0:
        return 0.0
    return float(row["margin_usd"]) * max(0.0, min(1.0, float(row["remaining_quantity"]) / initial))


def _save_trade(trade: Trade, timestamp: int, events: list[dict]) -> None:
    with get_db() as db:
        db.execute("""UPDATE v093_trades SET remaining_quantity=?,initial_stop=?,stop_loss=?,
            targets_json=?,target_index=?,realized_pnl=?,exit_fees=?,status=?,closed_at_ms=?,
            stop_pending_since_ms=?,stop_updates_json=?,
            cycle_number=?,cycle_entry_price=?,cycle_pending_since_ms=?,recovery_activated_at_ms=?,
            capacity_released=CASE
                WHEN capacity_released=1 OR ?=1 THEN 1 ELSE 0 END
            WHERE trade_id=?""",
            (trade.remaining_quantity, trade.initial_stop, trade.stop, json.dumps(trade.targets),
             trade.target_index, trade.realized_pnl, trade.exit_fees, trade.status,
             timestamp if trade.status != "ACTIVE" else None, trade.stop_pending_since,
             json.dumps(trade.stop_updates),
             trade.cycle_number, trade.cycle_entry_price, trade.cycle_pending_since_ms, trade.recovery_activated_at_ms,
             1 if (native_capacity_released(trade.direction, trade.entry, trade.stop, trade.target_index) if NATIVE
                   else any(e.get("type") == "TP1" for e in events)) else 0,
             trade.trade_id))
        for event in events:
            db.execute("""INSERT INTO v093_trade_events(trade_id,event_type,timestamp_ms,price,pnl,details_json)
                VALUES(?,?,?,?,?,?)""",
                (trade.trade_id, event["type"], event.get("timestamp", timestamp),
                 event.get("price"), event.get("pnl"), json.dumps(event, separators=(",", ":"))))
        if trade.stop_updates:
            latest = trade.stop_updates[-1]
            db.execute("UPDATE ob_setups SET initial_stop=?,stop_set_at_ms=?,targets_json=?,stop_pending_since_ms=NULL WHERE trade_id=?",
                       (trade.initial_stop, latest["timestamp"], json.dumps(trade.targets), trade.trade_id))
        if trade.status != "ACTIVE":
            _active_db_transaction.get()["closed"] = True
            db.execute("UPDATE ob_setups SET status=? WHERE trade_id=?",
                       (trade.status, trade.trade_id))


def _cycle_swing_stop(trade, candle_open, level, fill):
    with get_db() as db:
        setup = db.execute("SELECT created_at_ms FROM ob_setups WHERE trade_id=?", (trade.trade_id,)).fetchone()
    if setup is None:
        return None
    candles = _candles_since(trade.symbol, setup["created_at_ms"], candle_open)
    return cyclic_exits.confirmed_cycle_stop(
        trade, candles, candle_open + 60_000, level, fill,
        confirmed_pivots, atr, calculate_cycle_stop,
    )


def process_fallback_quotes(quotes):
    """Apply live touches only to trades with an armed fallback stop."""
    if not quotes:
        return
    with get_db() as db:
        rows = db.execute("""SELECT trade_id, symbol FROM v093_trades
            WHERE status='ACTIVE' AND recovery_activated_at_ms IS NULL
              AND json_extract(stop_updates_json, '$[#-1].reason') IN (?,?)""",
            tuple(sorted(cyclic_exits.TOUCH_REASONS))).fetchall()
        candidates = [row for row in rows if row["symbol"] in quotes]
        if not candidates:
            return
        db.execute("BEGIN IMMEDIATE")
        for row in candidates:
            trade = _load_trade(row["trade_id"])
            if trade.status != "ACTIVE" or trade.recovery_activated_at_ms is not None:
                continue
            price, event_ms, received_ms = quotes[row["symbol"]]
            timestamp = event_ms or received_ms
            events = cyclic_exits.close_on_price(trade, price, timestamp)
            if events:
                _save_trade(trade, timestamp, events)


def _record_retest_touch(setup: dict, minute_open: int, timestamp: int) -> bool:
    touch_count = int(setup["touch_count"])
    last_touch = setup["last_touch_at_ms"]
    bucket_open = minute_open // 300_000 * 300_000
    if touch_count and (last_touch is None or last_touch >= bucket_open):
        return True
    touch_count += 1
    quality = max(0.0, float(setup["score"]) - (touch_count - 1) * 20.0)
    with get_db() as db:
        db.execute("""UPDATE ob_setups SET touch_count=?,last_touch_at_ms=?,was_inside_ob=1
                      WHERE ob_id=?""", (touch_count, timestamp, setup["ob_id"]))
    setup.update(touch_count=touch_count, last_touch_at_ms=timestamp)
    _record_setup_event(setup["ob_id"], "OB_RETEST", timestamp,
                        {"touch_count": touch_count, "quality_score": quality})
    if touch_count < 4:
        return True
    _set_setup_status(setup["ob_id"], "INVALIDATED")
    _record_setup_event(setup["ob_id"], "OB_QUALITY_REJECTED", timestamp,
                        {"quality_score": quality})
    return False


def fresh_quote(event_ms: int, received_ms: int, now_ms: int) -> bool:
    return 0 <= now_ms - received_ms <= QUOTE_MAX_AGE_MS and 0 <= received_ms - event_ms <= QUOTE_MAX_AGE_MS


def process_entry_ticks(ticks, now_ms: int | None = None) -> None:
    if not ticks:
        return
    symbols = json.dumps(list({symbol for symbol, _, _ in ticks}))
    query = """SELECT * FROM ob_setups WHERE status='WAITING_1M_RETEST'
        AND retest_confirmed_at_ms IS NOT NULL AND symbol IN (SELECT value FROM json_each(?))"""
    with get_db() as db:
        if not db.execute(query + " LIMIT 1", (symbols,)).fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(query + " ORDER BY created_at_ms, ob_id", (symbols,)).fetchall()
        setups = {}
        for row in rows:
            setups.setdefault(row["symbol"], []).append(dict(row))
        now_ms = now_ms if now_ms is not None else time.time_ns() // 1_000_000
        for symbol, previous, current in ticks:
            if not previous:
                continue
            before, previous_event, previous_received = previous
            price, event, received = current
            if previous_event is None or event is None or event < previous_event:
                continue
            if not fresh_quote(event, received, now_ms) or not fresh_quote(previous_event, previous_received, now_ms):
                continue
            interval_open = event // 60_000 * 60_000
            cursor = _runtime_cursor(symbol, "1m")
            if cursor is None or cursor != interval_open - 60_000:
                continue
            for setup in list(setups.get(symbol, ())):
                armed = setup["retest_confirmed_at_ms"]
                expiry = setup["expires_at_ms"]
                if now_ms >= expiry or not (armed <= previous_event <= event < expiry):
                    continue
                edge = setup["entry"]
                crossed = before < edge <= price if setup["direction"] == "LONG" else before > edge >= price
                if not crossed:
                    continue
                if (not _record_retest_touch(setup, interval_open, event)
                        or _activate_setup(setup, event) or setup.get("_rejected")):
                    setups[symbol].remove(setup)


def _execute_book_exit(trade, book, now_ms, *, activation=False):
    bid, ask, event, received = book
    if not fresh_quote(event, received, now_ms) or not (isfinite(bid) and isfinite(ask) and 0 < bid <= ask):
        return None
    sign = 1 if trade.direction == "LONG" else -1
    price = bid if sign == 1 else ask
    net = recovery.net_liquidation_pnl(trade.entry, sign, trade.remaining_quantity, trade.realized_pnl, price)
    if trade.recovery_activated_at_ms is not None:
        reason, threshold = recovery.recovery_exit(net, trade.margin_usd)
        if reason is None:
            return None
    else:
        reason = "HARD_LOSS_25_PERCENT_MARGIN"
        threshold = -HARD_LOSS_MARGIN_FRACTION * trade.margin_usd
        if net > threshold:
            return None
    pnl = trade._close_fraction(1.0, price)
    trade.status = "TARGET HIT" if reason == "RECOVERY_TP" else "STOPPED OUT"
    return {"type": reason, "timestamp": now_ms if activation else event,
            "price": price, "pnl": pnl, "net_pnl": trade.realized_pnl,
            "threshold_pnl": threshold, "quote_event_ms": event,
            "quote_received_ms": received}


def process_hard_loss_quotes(books, now_ms: int | None = None) -> None:
    if not books:
        return
    symbols = json.dumps(list(books))
    query = """SELECT trade_id,symbol,opened_at_ms,recovery_activated_at_ms FROM v093_trades
        WHERE status='ACTIVE' AND symbol IN (SELECT value FROM json_each(?))"""
    with get_db() as db:
        if not db.execute(query + " LIMIT 1", (symbols,)).fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(query, (symbols,)).fetchall()
        now_ms = now_ms if now_ms is not None else time.time_ns() // 1_000_000
        for row in rows:
            book = books[row["symbol"]]
            event = book[2]
            recovery_at = row["recovery_activated_at_ms"]
            if event < max(row["opened_at_ms"], recovery_at or 0):
                continue
            if recovery_at is None:
                cursor = _runtime_cursor(row["symbol"], "1m")
                if cursor is not None and event < cursor + 60_000:
                    continue
            trade = _load_trade(row["trade_id"])
            exit_event = _execute_book_exit(trade, book, now_ms)
            if exit_event:
                _save_trade(trade, exit_event["timestamp"], [exit_event])


def _confirm_pending_stop(db, trade, candle, candle_close_ms, book):
    setup = db.execute("SELECT * FROM ob_setups WHERE trade_id=?", (trade.trade_id,)).fetchone()
    if setup is None:
        return []
    context = _candles_since(trade.symbol, setup["created_at_ms"], candle.timestamp)
    wanted = "LOW" if trade.direction == "LONG" else "HIGH"
    average = atr(context, 14)
    opened_at = trade.stop_pending_since or 0
    for swing in reversed(confirmed_pivots(context, "1m")):
        if not (swing.kind == wanted and swing.pivot_timestamp > setup["created_at_ms"]
                and swing.confirmed_timestamp <= candle_close_ms):
            continue
        stop = trade.update_stop_after_confirmed_swing(
            swing, _ob_from_row(setup), average or swing.atr_at_pivot,
            recorded_at_ms=max(swing.confirmed_timestamp, opened_at)
        )
        if stop is not None:
            break
    else:
        return []
    stop_at = trade.stop_updates[-1]["timestamp"]
    events = [{"type": "INITIAL_STOP_SET", "timestamp": stop_at, "stop": stop,
               "reason": "confirmed_2_right_candles"}]
    if not initial_stop_meets_minimum(initial_stop_distance(trade.entry, stop, trade.direction)):
        trade.recovery_activated_at_ms = candle_close_ms
        trade.targets.clear()
        events.append({"type": "RECOVERY_ACTIVATED", "timestamp": candle_close_ms,
                       "initial_stop": stop})
        if book is not None and book[2] >= opened_at:
            now_ms = time.time_ns() // 1_000_000
            exit_event = _execute_book_exit(trade, book, now_ms, activation=True)
            if exit_event:
                events.append(exit_event)
    return events


def _process_new_1m_candles_impl(
    symbols: Iterable[str], server_time: int,
    blocked_symbols: Iterable[str] | None = None,
    decision_times: dict | None = None,
    execution_books: dict | None = None,
) -> int:
    expire_unactivated_setups(server_time)
    processed = 0
    execution_books = execution_books or {}
    with get_db() as db:
        relevant = db.execute("""SELECT symbol FROM ob_setups WHERE status='WAITING_1M_RETEST'
            UNION SELECT symbol FROM v093_trades WHERE status='ACTIVE'""").fetchall()
    active_symbols = [r[0] for r in relevant]
    blocked = set(blocked_symbols or ())
    for symbol in active_symbols:
        if symbol in blocked:
            continue
        cursor = _runtime_cursor(symbol, "1m")
        if cursor is None:
            # Active trades and pending retests must never baseline to "now":
            # doing so could silently discard candles needed for processing.
            logger.error(
                "v0.93 1m processing skipped: missing runtime cursor | %s",
                symbol,
            )
            continue
        setups = [s for s in _load_waiting_setups(("WAITING_1M_RETEST",)) if s["symbol"] == symbol]
        while True:
            raw_batch = load_closed_candles_after(symbol, "1m", server_time, cursor, limit=500)
            batch = [Candle(c.timestamp, c.open, c.high, c.low, c.close, c.volume) for c in raw_batch]
            if not batch:
                break
            stopped_on_gap = False
            for candle in batch:
                if candle.timestamp != cursor + 60_000:
                    stopped_on_gap = True
                    break
                candle_close_ms = candle.timestamp + 60_000
                for setup in list(setups):
                    bos_close = setup["five_min_confirmed_at_ms"]
                    if bos_close is None or candle.timestamp < bos_close:
                        continue
                    ob = _ob_from_row(setup)
                    if ob_invalidated(ob, candle):
                        _set_setup_status(ob.ob_id, "INVALIDATED")
                        _record_setup_event(ob.ob_id, "OB_INVALIDATED", candle_close_ms,
                                            {"close": candle.close})
                        setups.remove(setup)
                        continue
                    if candle.low <= setup["entry"] <= candle.high:
                        if not _record_retest_touch(setup, candle.timestamp, candle_close_ms):
                            setups.remove(setup)
                            continue
                    if (setup["retest_confirmed_at_ms"] is None
                            and setup["ob_low"] <= candle.close <= setup["ob_high"]):
                        with get_db() as db:
                            db.execute("UPDATE ob_setups SET retest_confirmed_at_ms=? WHERE ob_id=?",
                                       (candle_close_ms, ob.ob_id))
                        setup["retest_confirmed_at_ms"] = candle_close_ms
                        _record_setup_event(ob.ob_id, "1M_CLOSED_INSIDE_OB", candle_close_ms,
                                            {"close": candle.close})

                with get_db() as db:
                    active_ids = [r[0] for r in db.execute("SELECT trade_id FROM v093_trades WHERE symbol=? AND status='ACTIVE' AND opened_at_ms<=?",
                                                           (symbol, candle.timestamp)).fetchall()]
                for trade_id in active_ids:
                    trade = _load_trade(trade_id)
                    if trade.stop is None:
                        with get_db() as db:
                            events = _confirm_pending_stop(
                                db, trade, candle, candle_close_ms, execution_books.get(symbol)
                            )
                    elif trade.recovery_activated_at_ms is None:
                        events = trade.process_candle(candle, _cycle_swing_stop)
                    else:
                        events = []
                    if events:
                        _save_trade(trade, max(event["timestamp"] for event in events), events)
                    processed += 1
                cursor = candle.timestamp
                _save_cursor(symbol, "1m", cursor)
                if decision_times is not None and (symbol, cursor) in decision_times:
                    decision_times[symbol, cursor] = time.time_ns() // 1_000_000
            if stopped_on_gap:
                break
            if len(batch) < 500:
                break
    return processed


def _serialize_setup_rows(rows) -> list[dict]:
    result = []
    for r in rows:
        d = dict(r)
        d["strategy_revision"] = BASE_STRATEGY_REVISION
        d.pop("leverage", None)
        d["score_parts"] = json.loads(d.pop("score_json") or "{}")
        try: d["direction_score_breakdown"] = json.loads(d.pop("direction_score_json", "{}") or "{}")
        except (TypeError, ValueError): d["direction_score_breakdown"] = {}
        d["total_score"] = float(d.get("score") or 0) + float(d.get("direction_score") or 0)
        d["quality_score"] = max(
            0.0, float(d["score"]) - max(0, int(d["touch_count"] or 0) - 1) * 20.0
        )
        d["targets"] = json.loads(d.pop("targets_json") or "[]")
        with get_db() as db:
            latest = db.execute("SELECT close,timestamp FROM candles WHERE symbol=? AND interval='1m' ORDER BY timestamp DESC LIMIT 1", (d["symbol"],)).fetchone()
            ticker = db.execute("SELECT last_price,event_time_ms FROM market_tickers WHERE symbol=? AND price_received_at_ms>=?", (d["symbol"],int(time.time()*1000)-30_000)).fetchone()
        d["current_price"] = float(ticker["last_price"]) if ticker and ticker["last_price"] else (float(latest["close"]) if latest else None)
        d["current_price_timestamp"] = int(ticker["event_time_ms"]) if ticker else (int(latest["timestamp"]) if latest else None)
        result.append(d)
    return result


def list_v093_setups() -> list[dict]:
    """Current Signals page contains only unactivated, unexpired pending setups."""
    cutoff = time.time_ns() // 1_000_000 - SETUP_TTL_MS
    with get_db() as db:
        rows = db.execute(
            """SELECT * FROM ob_setups
               WHERE status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')
                 AND created_at_ms>?
               ORDER BY (score + COALESCE(direction_score,0)) DESC, created_at_ms DESC""", (cutoff,)
        ).fetchall()
    return _serialize_setup_rows(rows)


def _setup_history(limit=-1, offset=0):
    cutoff = time.time_ns() // 1_000_000 - SETUP_TTL_MS
    recent_outcomes = """FROM ob_setups
        WHERE status NOT IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')
          AND created_at_ms>?"""
    with get_db() as db:
        db.execute("BEGIN")
        total = db.execute(f"SELECT count(*) {recent_outcomes}", (cutoff,)).fetchone()[0]
        rows = db.execute(f"""SELECT * {recent_outcomes}
            ORDER BY (score + COALESCE(direction_score,0)) DESC, created_at_ms DESC, ob_id
            LIMIT ? OFFSET ?""", (cutoff, limit, offset)).fetchall()
        result = _serialize_setup_rows(rows)
        for item in result:
            events = db.execute(
                """SELECT event_type,timestamp_ms,details_json FROM v093_setup_events
                   WHERE ob_id=? ORDER BY id""", (item["ob_id"],)
            ).fetchall()
            item["events"] = [
                {"event_type": e["event_type"], "timestamp_ms": e["timestamp_ms"],
                 "details": json.loads(e["details_json"] or "{}")}
                for e in events
            ]
        return result, total


def list_v093_setup_history() -> list[dict]:
    """Non-pending setup outcomes within the signal lifetime."""
    return _setup_history()[0]


def page_v093_setup_history(page: int | None, size: int = 25) -> dict:
    limit, offset = (-1, 0) if page is None else (size, (page - 1) * size)
    # SQLite integers are signed 64-bit, while the API accepts arbitrary page numbers.
    if offset >= 2**63:
        limit, offset = 0, 0
    rows, total = _setup_history(limit, offset)
    return {"setups": rows, "total": total, "page_size": size}


def list_v093_trades(status: str | None = None, *, include_marks: bool = True, closed_only=False, window=None) -> list[dict]:
    with get_db() as db:
        query = """SELECT t.*,s.score AS ob_score,s.score_json AS ob_score_json,
            s.ob_high AS ob_high,s.ob_low AS ob_low,
            (COALESCE(s.score,0)+COALESCE(s.direction_score,0)) AS total_score,
            s.direction_score AS direction_score,s.direction_score_json AS direction_score_json
            FROM v093_trades t LEFT JOIN ob_setups s ON s.ob_id=t.ob_id"""
        if closed_only:
            query += """ WHERE t.status!='ACTIVE' ORDER BY t.closed_at_ms DESC,
                (SELECT MAX(e.id) FROM v093_trade_events e WHERE e.trade_id=t.trade_id) DESC,
                t.rowid DESC"""
            rows = db.execute(query + (" LIMIT ? OFFSET ?" if window else ""), window or ()).fetchall()
        elif status:
            rows = db.execute(query + " WHERE t.status=? ORDER BY total_score DESC,t.opened_at_ms DESC", (status,)).fetchall()
        else:
            rows = db.execute(query + " ORDER BY total_score DESC,t.opened_at_ms DESC").fetchall()
    result = []
    for r in rows:
        d = dict(r)
        if NATIVE:
            d["capacity_released"] = int(native_capacity_released(d["direction"], d["entry_price"], d["stop_loss"], d["target_index"]))
            d["remaining_margin_usd"] = remaining_margin_usd(d)
        d["strategy_revision"] = BASE_STRATEGY_REVISION
        d["entry_fee"] = d["entry_price"] * d["initial_quantity"] * FEE_RATE
        d["total_fees"] = d["entry_fee"] + d["exit_fees"]
        d["net_realized_pnl"] = d["realized_pnl"]
        d["gross_realized_pnl"] = d["realized_pnl"] + d["total_fees"]
        d["btc_sma_snapshot"] = json.loads(d.pop("btc_sma_snapshot_json"))
        d["fee_status"] = "PAPER FILLS"
        d["estimated_fees"] = d["total_fees"]
        for key in ("leverage", "cycle_number", "cycle_entry_price", "cycle_pending_since_ms"):
            d.pop(key, None)
        is_recovery = d["recovery_activated_at_ms"] is not None
        d["management_mode"] = "RECOVERY" if is_recovery else ("PENDING SL" if d["initial_stop"] is None else "NORMAL")
        if is_recovery and d["remaining_quantity"] > 0:
            sign = 1 if d["direction"] == "LONG" else -1
            for field, fraction in (("recovery_target", recovery.TARGET_MARGIN_FRACTION),
                                    ("recovery_hard_loss", -recovery.LOSS_MARGIN_FRACTION)):
                d[field] = recovery.threshold_price(
                    d["entry_price"], sign, d["remaining_quantity"], d["realized_pnl"],
                    fraction * d["margin_usd"],
                )
        d["targets"] = json.loads(d.pop("targets_json") or "[]")
        try: d["ob_score_breakdown"] = json.loads(d.pop("ob_score_json", "{}") or "{}")
        except (TypeError, ValueError): d["ob_score_breakdown"] = {}
        try: d["direction_score_breakdown"] = json.loads(d.pop("direction_score_json", "{}") or "{}")
        except (TypeError, ValueError): d["direction_score_breakdown"] = {}
        d["total_score"] = float(d.get("total_score") or 0)
        d["stop_updates"] = json.loads(d.pop("stop_updates_json") or "[]")
        with get_db() as db:
            from app.trading.target_audit import read_plan
            d.update(read_plan(db,r))
            ev = db.execute("SELECT event_type,timestamp_ms,price,pnl,details_json FROM v093_trade_events WHERE trade_id=? ORDER BY timestamp_ms,id",
                            (d["trade_id"],)).fetchall()
            if include_marks:
                latest = db.execute("SELECT close,timestamp FROM candles WHERE symbol=? AND interval='1m' ORDER BY timestamp DESC LIMIT 1",
                                    (d["symbol"],)).fetchone()
                ticker = db.execute("SELECT last_price,event_time_ms FROM market_tickers WHERE symbol=? AND price_received_at_ms>=?", (d["symbol"],int(time.time()*1000)-30_000)).fetchone()
        d["events"] = [dict(e, details={k:v for k,v in json.loads(e["details_json"] or "{}").items() if k != "leverage"}) for e in ev]
        if any(e["event_type"]=="STOP_LOSS" and e["details"].get("estimated") for e in d["events"]):
            d["fee_status"] = "ESTIMATED · 0.5R REPLAY"
            d["estimated_fees"] = True
        if include_marks:
            d["current_price"] = float(ticker["last_price"]) if ticker and ticker["last_price"] else (float(latest["close"]) if latest else None)
            d["current_price_timestamp"] = int(ticker["event_time_ms"]) if ticker else (int(latest["timestamp"]) if latest else None)
            if d["current_price"] is not None and d["status"] == "ACTIVE":
                sign = 1.0 if d["direction"] == "LONG" else -1.0
                d["unrealized_pnl"] = (d["current_price"] - d["entry_price"]) * sign * d["remaining_quantity"]
            else:
                d["unrealized_pnl"] = 0.0
            d["unrealized_pnl_percent"] = 100 * d["unrealized_pnl"] / d["margin_usd"] if d["margin_usd"] else 0
        result.append(d)
    return result


def close_v093_trade(trade_id: str, exit_price: float, timestamp_ms: int, *, live=None) -> dict:
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        trade = _load_trade(trade_id)
        if NATIVE:
            from app.trading.native_execution import quote_valid
            timestamp_ms = time.time_ns() // 1_000_000
            book = live.books.get(trade.symbol) if live and live.connected else None
            if not quote_valid(book, timestamp_ms) or timestamp_ms-book[2] > 5000 or live.books.get(trade.symbol) is not book:
                raise ValueError("Fresh executable quote required")
            exit_price = book[0 if trade.direction == "LONG" else 1]
        if trade.status != "ACTIVE" or not isfinite(exit_price) or exit_price <= 0:
            raise ValueError("Trade is not active or exit price is invalid")
        pnl = trade._close_fraction(1.0, exit_price)
        trade.status = "CLOSED"
        event = {"type": "MANUAL_CLOSE", "timestamp": timestamp_ms, "price": exit_price, "pnl": pnl}
        _save_trade(trade, timestamp_ms, [event])
        return {"trade_id": trade_id, "status": trade.status, "realized_pnl": trade.realized_pnl}


# Atomic processing boundary: nested database operations share one transaction.
def process_new_5m_bos(symbols: Iterable[str], server_time: int) -> int:
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        return _process_new_5m_bos_impl(symbols, server_time)


def process_new_5m_candles(
    symbols: Iterable[str], server_time: int,
    blocked_symbols: Iterable[str] | None = None,
) -> int:
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        return _process_new_5m_candles_impl(symbols, server_time, blocked_symbols)


def process_new_1m_candles(
    symbols: Iterable[str], server_time: int,
    blocked_symbols: Iterable[str] | None = None,
    decision_times: dict | None = None,
    execution_books: dict | None = None,
) -> int:
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        return _process_new_1m_candles_impl(symbols, server_time, blocked_symbols, decision_times, execution_books)
