"""On-demand, read-only views of recorded market and trading state."""
from contextlib import closing
import asyncio
import math
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Literal

from anyio import CapacityLimiter, to_thread
from fastapi import HTTPException, Query
from fastapi.responses import FileResponse

from app.core import database
from app.market.candles import INTERVAL_MS as TIMEFRAME_MS, parse_candle
from app.strategy.native_mode import NATIVE
from app.web.chart_indicators import cached_overlays, build_overlays
from app.signals.evaluation_repository import SIGNAL_TTL_MS

workers = CapacityLimiter(2)
assets = Path(__file__).parent
PAGE_SIZE = 299
DELTA_SIZE = 60
LIVE_SNAPSHOT_TTL = 5
_live_cache = {}
_live_lock = asyncio.Lock()
_live_api = lambda: None

def configure_live_source(provider):
    global _live_api
    _live_api = provider


def parse_current_candle(raw, interval, now_ms):
    duration = TIMEFRAME_MS[interval]
    bucket = now_ms // duration * duration
    for row in reversed(raw):
        c = parse_candle(row)
        if c.timestamp != bucket:
            continue
        values = (c.open, c.high, c.low, c.close)
        if all(math.isfinite(x) and x > 0 for x in values) and c.low <= min(c.open,c.close) <= max(c.open,c.close) <= c.high:
            return dict(timestamp=c.timestamp,open=c.open,high=c.high,low=c.low,close=c.close)
    return None


async def current_snapshot(symbol, interval):
    # Only requested chart symbols; reuse the engine's existing rate limiter.
    key = symbol, interval
    async with _live_lock:
        now = time.time_ns() // 1_000_000
        bucket = now // TIMEFRAME_MS[interval] * TIMEFRAME_MS[interval]
        cached = _live_cache.get(key)
        if cached and cached[0] == bucket and time.monotonic() - cached[1] < LIVE_SNAPSHOT_TTL:
            return cached[2]
        api = _live_api()
        if api is None:
            return None
        try:
            raw = await asyncio.wait_for(api.klines(symbol,interval=interval,limit=2),timeout=2.5)
            result = parse_current_candle(raw,interval,time.time_ns()//1_000_000)
        except Exception:
            result = None
        if len(_live_cache) >= 128:
            _live_cache.pop(next(iter(_live_cache)))
        _live_cache[key] = (bucket,time.monotonic(),result)
        return result

pending = {"WAITING_5M_CONFIRMATION", "WAITING_1M_RETEST"}
setup_fields = ("symbol", "direction", "status", "entry", "ob_low", "ob_high",
                "created_at_ms", "five_min_confirmed_at_ms", "retest_confirmed_at_ms",
                "initial_stop", "targets_json")
trade_fields = ("direction", "status", "entry_price", "initial_stop", "stop_loss",
                "targets_json", "target_index", "initial_quantity", "remaining_quantity",
                "opened_at_ms", "closed_at_ms", "structural_r", "execution_r",
                "stop_updates_json", "target_fee_rate", "realized_pnl")


def chart_enabled():
    return os.environ.get("MCORE_CHART_ENABLED", "1") == "1"


def require_enabled():
    if not chart_enabled():
        raise HTTPException(404, "Chart is disabled")


def chart_page():
    require_enabled()
    return FileResponse(assets / "chart.html")


def chart_library():
    require_enabled()
    return FileResponse(assets / "vendor/lightweight-charts-5.2.0.js", media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


def chart_script():
    require_enabled()
    return FileResponse(assets / "chart.js", media_type="text/javascript")


def chart_state(db, kind, key):
    trade = None
    if kind == "trade":
        trade = db.execute("SELECT * FROM v093_trades WHERE trade_id=?", (key,)).fetchone()
        if trade is None:
            raise HTTPException(404, "Trade not found")
        key = trade["ob_id"]
    setup = db.execute("SELECT * FROM ob_setups WHERE ob_id=?", (key,)).fetchone()
    if trade is None and (setup is None
                          or setup["created_at_ms"] + SIGNAL_TTL_MS <= time.time_ns() // 1_000_000):
        raise HTTPException(404, "Signal not found")
    setup_record = dict(setup) if setup else {}
    state = {field: setup_record[field] for field in setup_fields if field in setup_record}
    if trade is not None:
        trade_record = dict(trade)
        state.update({field: trade_record.get(field) for field in trade_fields})
        state["symbol"] = trade["symbol"]
        if trade_record.get("recovery_activated_at_ms") is not None:
            state["stop_loss"] = None
            state["initial_stop"] = None
        state["events"] = [dict(row) for row in db.execute(
            """SELECT event_type, timestamp_ms, price, pnl, details_json FROM v093_trade_events
               WHERE trade_id=? AND (pnl IS NOT NULL OR event_type IN ('EMERGENCY_STOP','STOP_LOSS','MANUAL_CLOSE'))
               ORDER BY id DESC LIMIT 32""", (trade["trade_id"],),
        )][::-1]
    elif setup["trade_id"]:
        state["trade_id"] = setup["trade_id"]
    state["targets"] = json.loads(state.pop("targets_json", None) or "[]")
    state["stop_updates"] = json.loads(state.pop("stop_updates_json", None) or "[]")
    active = state["status"] == "ACTIVE" if trade else state["status"] in pending
    state["active"] = active
    cutoff = state.get("closed_at_ms")
    if not active and not cutoff:
        if trade:
            cutoff = max((item["timestamp_ms"] for item in state["events"]), default=state["opened_at_ms"])
        else:
            cutoff = db.execute(
                "SELECT MAX(timestamp_ms) FROM v093_setup_events WHERE ob_id=?", (key,)
            ).fetchone()[0] or state["created_at_ms"]
    return state, cutoff


def get_live_candle(symbol, interval):
    with database.get_db() as db:
        row = db.execute(
            "SELECT timestamp,open,high,low,close FROM live_klines WHERE symbol=? AND interval=?",
            (symbol, interval),
        ).fetchone()
    return dict(row) if row else None


def live_candle(symbol, interval, bucket, minute_rows):
    live = get_live_candle(symbol, interval)
    if live and live["timestamp"] == bucket:
        return live
    if NATIVE or interval == "1m":
        return None

    # Toobit streams 1m and 5m. Build only the current higher-timeframe
    # candle from the existing 1m feed and persisted closed minutes.
    minute = get_live_candle(symbol, "1m")
    if minute and bucket <= minute["timestamp"] < bucket + TIMEFRAME_MS[interval]:
        if not minute_rows or minute["timestamp"] > minute_rows[-1]["timestamp"]:
            minute_rows.append(minute)
    if not minute_rows:
        return None
    return {"timestamp": bucket, "open": minute_rows[0]["open"],
            "high": max(row["high"] for row in minute_rows),
            "low": min(row["low"] for row in minute_rows), "close": minute_rows[-1]["close"]}


def read_chart(kind, key, after, version, live_version, interval, before):
    with closing(sqlite3.connect(database.DB_PATH.as_uri() + "?mode=ro", uri=True, timeout=0.15)) as db:
        db.row_factory = sqlite3.Row
        deadline = time.monotonic() + 0.18
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        db.execute("BEGIN")
        state, cutoff = chart_state(db, kind, key)
        now = int(time.time() * 1000)
        length = TIMEFRAME_MS[interval]
        bucket = now // length * length
        start = 0
        upper = now
        if interval == "1m":
            announced = state.get("created_at_ms")
            start = (announced + length - 1) // length * length if announced is not None else now + length
            upper = min(now, cutoff) if cutoff is not None else now
        last_closed = upper // length * length - length
        if before is not None:
            last_closed = min(last_closed, before - 1)
        low = max(start, after + 1) if after is not None else start
        order = "ASC" if after is not None else "DESC"
        limit = PAGE_SIZE if after is None else DELTA_SIZE
        rows = [dict(row) for row in db.execute(
            f"""SELECT timestamp, open, high, low, close FROM candles
                WHERE symbol=? AND interval=? AND timestamp BETWEEN ? AND ?
                ORDER BY timestamp {order} LIMIT ?""",
            (state["symbol"], interval, low, last_closed, limit + 1),
        )]
        more = len(rows) > limit
        candles = rows[:limit]
        if after is None:
            candles.reverse()
        cursor = candles[-1]["timestamp"] if candles else after
        live = None
        if state["active"] and before is None and not (after is not None and more) and bucket >= start:
            minutes = []
            if not NATIVE and interval != "1m":
                minutes = [dict(row) for row in db.execute(
                    """SELECT timestamp, open, high, low, close FROM candles
                       WHERE symbol=? AND interval='1m' AND timestamp BETWEEN ? AND ?
                       ORDER BY timestamp""",
                    (state["symbol"], bucket, now // 60_000 * 60_000 - 60_000),
                )]
            live = live_candle(state["symbol"], interval, bucket, minutes)
    live_key = digest(live) if live else None
    state_key = digest(state)
    return {"state": state if version != state_key else None, "version": state_key,
            "candles": candles, "cursor": cursor,
            "before": candles[0]["timestamp"] if more and after is None else None,
            "more_after": more and after is not None,
            "_live_symbol": state["symbol"] if NATIVE and state["active"] and before is None and not (after is not None and more) else None,
            "live": live if live_key != live_version else None, "live_version": live_key}


def digest(value):
    return hashlib.blake2s(json.dumps(value, sort_keys=True).encode(), digest_size=12).hexdigest()


async def chart_data(kind: Literal["setup", "trade"], key: str,
                     after: int | None = Query(None, ge=0),
                     version: str | None = Query(None, max_length=24),
                     live_version: str | None = Query(None, max_length=24),
                     interval: Literal["1m", "5m", "15m", "1h", "4h", "1d"] = "1h" if NATIVE else "1m",
                     before: int | None = Query(None, ge=0)):
    if before is not None and after is not None:
        raise HTTPException(422, "Choose one candle cursor")
    require_enabled()
    if len(key) > 160:
        raise HTTPException(404, "Chart record not found")
    if workers.borrowed_tokens >= workers.total_tokens:
        raise HTTPException(503, "Chart is busy")
    try:
        result = await to_thread.run_sync(read_chart, kind, key, after, version, live_version, interval, before, limiter=workers)
        symbol = result.pop('_live_symbol', None)
        if symbol and interval in ('15m','1h','4h','1d'):
            live = await current_snapshot(symbol, interval)
            live_key = digest(live) if live else None
            result['live'] = live if live_key != live_version else None
            result['live_version'] = live_key
        return result
    except sqlite3.Error as exc:
        raise HTTPException(503, "Chart data temporarily unavailable") from exc


async def chart_indicators(kind: Literal["setup","trade"], key: str,
                           snapshot: Literal["signal","latest"]="signal"):
    require_enabled()
    if not NATIVE or len(key)>160:
        raise HTTPException(404,"Indicators unavailable")
    def read():
        with closing(sqlite3.connect(database.DB_PATH.as_uri()+"?mode=ro",uri=True,timeout=.5)) as db:
            db.row_factory=sqlite3.Row
            state,cutoff=chart_state(db,kind,key)
        now=int(time.time()*1000)
        end=(state.get("created_at_ms") if snapshot=="signal" else (min(now,cutoff) if cutoff else now))
        end=end//3_600_000*3_600_000
        result=cached_overlays(state["symbol"],end)
        if result["missing"]:
            result=build_overlays(state["symbol"],end)
        return result
    if workers.borrowed_tokens>=workers.total_tokens:
        raise HTTPException(503,"Chart busy")
    return await to_thread.run_sync(read,limiter=workers)
