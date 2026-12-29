import asyncio
import hashlib
import json
import logging
import time

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
import csv
import io

from app.core.database import init_db, get_db
from app.strategy.native_mode import NATIVE
from app.market.data_engine import DataEngine
from app.market.candle_repository import load_closed_candles
from app.signals.evaluation_repository import evaluation_counts, get_recent_evaluations
from app.trading import v093_service as ledger
from app.trading.v093_service import (
    HARD_LOSS_MARGIN_FRACTION, STRATEGY_REVISION, expire_unactivated_setups, init_v093_schema, list_v093_setups, page_v093_setup_history, list_v093_trades,
    RECONSTRUCTED_EQUITY_CUTOFF_KEY, close_v093_trade, list_equity_snapshots, record_equity_snapshot, btc_snapshot,
    BASE_STRATEGY_REVISION, STRATEGY_REVISION, SIGNAL_MIN_OB_SCORE, account_values,
    SIGNAL_MIN_DIRECTION_SCORE, SIGNAL_MIN_TOTAL_SCORE,
)

from app.trading.paper_risk import FEE_RATE
from app.trading.recovery import TARGET_MARGIN_FRACTION, LOSS_MARGIN_FRACTION
from app.web.chart import chart_data, chart_library, chart_page, chart_script, configure_live_source, chart_indicators

logger = logging.getLogger("mcore.engine.lifecycle")
app = FastAPI(title="M-CORE v0.971", version="0.971")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.add_api_route("/chart", chart_page, methods=["GET"])
app.add_api_route("/chart/chart.js", chart_script, methods=["GET"])
app.add_api_route("/chart/lightweight-charts-5.2.0.js", chart_library, methods=["GET"])
app.add_api_route("/api/chart/{kind}/{key}", chart_data, methods=["GET"])
app.add_api_route("/api/chart/{kind}/{key}/indicators", chart_indicators, methods=["GET"])
ENGINE_RUNTIME = {"engine": None, "task": None, "shutting_down": False}
configure_live_source(lambda: ENGINE_RUNTIME["engine"].api if ENGINE_RUNTIME["engine"] else None)


async def engine_supervisor():
    while not ENGINE_RUNTIME["shutting_down"]:
        engine = DataEngine()
        ENGINE_RUNTIME["engine"] = engine
        try:
            logger.info("Starting M-CORE v0.971 data engine")
            await engine.run_forever()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Engine terminated unexpectedly")
        finally:
            if ENGINE_RUNTIME["engine"] is engine:
                ENGINE_RUNTIME["engine"] = None
        if not ENGINE_RUNTIME["shutting_down"]:
            await asyncio.sleep(5)


from app.trading import lab as lab_report


@app.get("/api/lab")
def lab_metrics():
    return lab_report.load()


@app.on_event("startup")
async def startup():
    init_db()
    init_v093_schema()
    if NATIVE:
        from app.trading.native_setups import init_native_setup_schema
        init_native_setup_schema()
        from app.trading import dynamic
        if dynamic.enabled():
            dynamic.init()
        lab_report.start()
    now_ms = time.time_ns() // 1_000_000
    expire_unactivated_setups(now_ms)
    if not NATIVE:
        record_equity_snapshot(now_ms)
    loop = asyncio.get_running_loop()
    app.state.history_changed = asyncio.Event()
    app.state.history_version = time.time_ns()
    def notify_history():
        app.state.history_version += 1
        old, app.state.history_changed = app.state.history_changed, asyncio.Event()
        old.set()
    ledger.history_listener = lambda: loop.call_soon_threadsafe(notify_history)
    ENGINE_RUNTIME["shutting_down"] = False
    if NATIVE:
        from app.trading.strategy_markers import record
        marker = record()
        if marker:
            logger.info("Snapshot strategy activation: %s", marker)
    ENGINE_RUNTIME["task"] = asyncio.create_task(engine_supervisor())
    logger.info("M-CORE v0.971 startup complete; fresh strategy database initialized")


@app.on_event("shutdown")
async def shutdown():
    ledger.history_listener = None
    ENGINE_RUNTIME["shutting_down"] = True
    engine, task = ENGINE_RUNTIME["engine"], ENGINE_RUNTIME["task"]
    if engine:
        engine.running = False
    if task and not task.done():
        if NATIVE:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        else:
            await task
    if NATIVE:
        await asyncio.to_thread(lab_report.stop)
    ENGINE_RUNTIME["engine"] = None
    ENGINE_RUNTIME["task"] = None


@app.get("/api/health")
def health():
    with get_db() as db:
        db.execute("SELECT 1").fetchone()
    return {"status": "OK", "service": "M-CORE v0.982" if NATIVE else "M-CORE v0.971"}


@app.get("/api/engine/status")
def engine_status(compact: bool = False):
    engine, task = ENGINE_RUNTIME["engine"], ENGINE_RUNTIME["task"]
    ws = engine.ws_client if engine else None
    now_ms = int(time.time() * 1000)
    if compact:
        return {"contracts": len(engine.contracts) if engine else 0,
                "websocket_connected": bool(ws and ws.connected),
                "websocket_stale": bool(not ws or not ws.last_message_ms or now_ms-ws.last_message_ms > 30_000)}
    return {"running": bool(task and not task.done() and engine and engine.running),
            "paper_only": True,
            "native_hourly": NATIVE,
            "entry_enabled": bool(engine and engine.native_admission) if NATIVE else True,
            "real_orders": False,
            "strategy_revision": STRATEGY_REVISION,
            "execution_rules": {
                "entry": ("closed_1h_bos_then_closed_15m_inside_ob_then_live_edge_cross" if NATIVE else "closed_5m_bos_then_closed_1m_inside_ob_then_live_edge_cross"),
                "hard_loss_margin_fraction": HARD_LOSS_MARGIN_FRACTION,
                "hard_loss_quote": "bid_for_long_ask_for_short",
                "recovery_target_margin_fraction": None if NATIVE else TARGET_MARGIN_FRACTION,
                "recovery_hard_loss_margin_fraction": None if NATIVE else LOSS_MARGIN_FRACTION,
            },
            "fresh_book_symbols": sum(
                0 <= now_ms - stamp <= 30_000 for stamp in engine.book_event_times.values()
            ) if engine else 0,
            "price_flush_ms": engine.price_flush_ms if engine else None,
            "performance": engine.performance_snapshot() if engine else {},
            "book_coverage": engine.book_coverage_snapshot(now_ms) if engine and NATIVE else {},
            "execution_queue_depth": engine.execution_queue.qsize() if engine else 0,
            "execution_backpressure": engine.execution_backpressure if engine else 0,
            "execution_errors": engine.execution_errors if engine else 0,
            "evaluation_process_jobs": engine.evaluation_process_jobs if engine else 0,
            "evaluation_process_errors": engine.evaluation_process_errors if engine else 0,
            "evaluation_process_workers": 1 if engine and engine.evaluation_pool else 0,
            "execution_batches": engine.execution_batches if engine else 0,
            "execution_messages": engine.execution_messages if engine else 0,
            "execution_expired_messages": engine.execution_expired_messages if engine else 0,
            "execution_queue_high_water": engine.execution_queue_high_water if engine else 0,
            "fresh_book_symbols_5s": sum(0<=now_ms-stamp<=5000 for stamp in tuple(engine.book_event_times.values())) if engine else 0,
            "contracts": len(engine.contracts) if engine else 0,
            "websocket_connected": bool(ws and ws.connected),
            "websocket_stale": bool(not ws or not ws.last_message_ms or int(time.time()*1000)-ws.last_message_ms>30_000),
            "websocket_last_message_ms": ws.last_message_ms if ws else None,
            "startup_feed_delays_ms": getattr(ws, "startup_delays", []),
            "websocket_reconnects": ws.reconnects if ws else 0,
            "websocket_receive_timeouts": ws.receive_timeouts if ws else 0,
            "websocket_heartbeat_errors": ws.heartbeat_errors if ws else 0,
            "websocket_last_disconnect_reason": ws.last_disconnect_reason if ws else None}


@app.get("/api/market/prices/stream")
async def market_prices(request: Request, symbols: str = Query(max_length=16_384)):
    requested = frozenset(symbols.split(","))
    if len(requested) > 600:
        raise HTTPException(400, "Too many symbols")

    async def events():
        while not await request.is_disconnected():
            engine = ENGINE_RUNTIME["engine"]
            if engine is None:
                yield 'data: {"connected":false,"quotes":{}}\n\n'
                await asyncio.sleep(1)
                continue
            live = engine.live_prices
            watched = requested & engine.native_quote_symbols if NATIVE else ()
            live.viewers.update(watched)
            try:
                async for frame in engine.live_prices.frames(requested, display=NATIVE and request.query_params.get("view")=="book"):
                    if ENGINE_RUNTIME["engine"] is not engine:
                        yield 'data: {"connected":false,"quotes":{}}\n\n'
                        break
                    yield f"data: {json.dumps(frame, separators=(',', ':'))}\n\n"
            finally:
                for symbol in watched:
                    live.viewers[symbol] -= 1
                    if not live.viewers[symbol]:
                        del live.viewers[symbol]

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"})


@app.get("/api/stats")
def stats():
    eval_count, symbols_count = evaluation_counts()
    with get_db() as db:
        candles_count = db.execute("SELECT COUNT(*) FROM candles").fetchone()[0]
    return {"evaluations": eval_count, "evaluated_symbols": symbols_count, "candles": candles_count}


@app.get("/api/evaluations")
def evaluations(symbol: str | None = None, limit: int = Query(default=100, ge=1, le=1000)):
    result = get_recent_evaluations(symbol=symbol, limit=limit)
    return {"count": len(result), "evaluations": result}




@app.get("/api/market/candles")
def market_candles(symbol: str, interval: str = "1m", limit: int = Query(default=500, ge=1, le=1000)):
    if interval not in ("1m", "5m", "15m", "1h", "4h", "1d"):
        raise HTTPException(status_code=400, detail="Unsupported interval")
    candles = load_closed_candles(symbol, interval, int(time.time() * 1000), limit)
    with get_db() as db:
        quote = db.execute("SELECT last_price,bid,ask,event_time_ms FROM market_tickers WHERE symbol=?", (symbol,)).fetchone()
        live = db.execute("SELECT timestamp,open,high,low,close,volume,updated_at_ms FROM live_klines WHERE symbol=? AND interval=?", (symbol,interval)).fetchone()
    return {"symbol": symbol, "interval": interval,
        "ticker": dict(quote) if quote else None,
        "live_candle": dict(live) if live else None, "candles": [
        {"timestamp": c.timestamp, "open": c.open, "high": c.high, "low": c.low, "close": c.close, "volume": c.volume}
        for c in candles
    ]}

# Quote updates travel separately on the unbuffered book stream. Versions
# describe complete ledger rows, including nested events, stops and targets.
_DISPLAY_FIELDS = frozenset({"current_price", "current_price_timestamp", "current_price_source",
                            "unrealized_pnl", "unrealized_pnl_percent"})


def _dashboard_rows(kind, rows, known):
    if known is None:
        return {kind: rows}
    previous = set(known.split(","))
    versions, changed = [], []
    for row in rows:
        static = {k: v for k, v in row.items() if k not in _DISPLAY_FIELDS}
        encoded = json.dumps(static, sort_keys=True, separators=(",", ":")).encode()
        version = hashlib.blake2s(encoded, digest_size=12).hexdigest()
        versions.append(version)
        if version not in previous:
            changed.append(dict(row, _version=version))
    # The complete ordered manifest also communicates removals and reordering.
    return {kind: changed, "versions": versions}


@app.get("/api/v093/setups")
def v093_setups(known: str | None = None):
    from app.exchange.toobit import stable_base
    items = [r for r in list_v093_setups() if not stable_base(r["symbol"])]
    if NATIVE:
        engine = ENGINE_RUNTIME["engine"]
        now = time.time_ns() // 1_000_000
        for row in items:
            q = engine.live_prices.display_quote(row["symbol"], now) if engine else None
            row["current_price_source"] = q[5] if q else "unavailable"
            row["current_price"] = q[0] if q else None
            row["current_price_timestamp"] = q[1] if q else None
    return {"count": len(items), **_dashboard_rows("setups", items, known)}


@app.get("/api/v093/setups/history")
def v093_setup_history(page: int | None = Query(default=None, ge=1)):
    return page_v093_setup_history(page if isinstance(page, int) else None)


@app.get("/api/v093/trades/active")
def v093_active_trades(display: bool = False, known: str | None = None):
    if NATIVE:
        rows = list_v093_trades("ACTIVE", include_marks=False)
        engine = ENGINE_RUNTIME["engine"]
        now = time.time_ns() // 1_000_000
        from app.exchange.toobit import round_exit_price

        for row in rows:
            symbol = row["symbol"]
            q = engine.live_prices.display_quote(symbol, now) if engine else None
            long = row["direction"] == "LONG"
            tick = getattr(engine, "native_price_ticks", {}).get(symbol)
            if tick:
                sign = 1 if long else -1
                filled = row["target_index"]
                row["targets"] = row["targets"][:filled] + [
                    round_exit_price(target,sign,tick) for target in row["targets"][filled:]
                ]
                if row["stop_loss"] is not None:
                    row["stop_loss"] = round_exit_price(row["stop_loss"],sign,tick)
            side = "bid" if long else "ask"
            mark = engine.live_prices.marks.get(symbol) if engine else None
            if q and q[5] == "mid":
                price, stamp, source = q[3 if long else 4], q[1], side
            elif mark:
                price, stamp, source = mark[0 if long else 1], mark[2], "last_known_"+side
            else:
                with get_db() as db:
                    old = db.execute("SELECT bid,ask,updated_at_ms FROM market_tickers WHERE symbol=?", (symbol,)).fetchone()
                price, stamp, source = (old[side], old[2], "last_known_"+side) if old and old[side] else (None, None, "unavailable")
            pnl = None if price is None else ((price-row["entry_price"])*(1 if long else -1)-price*FEE_RATE)*row["remaining_quantity"]
            row.update(current_price=price, current_price_timestamp=stamp, current_price_source=source,
                       unrealized_pnl=pnl, unrealized_pnl_percent=100*pnl/row["margin_usd"] if pnl is not None and row["margin_usd"] else None)
        return {**_dashboard_rows("trades", rows, known), "exit_fee_rate": FEE_RATE}
    if display:
        return {"trades": list_v093_trades("ACTIVE", include_marks=False), "exit_fee_rate": FEE_RATE}
    return {"trades": list_v093_trades("ACTIVE")}


@app.get("/api/v093/trades/history")
def v093_trade_history(page: int | None = Query(default=None, ge=1)):
    size = 25
    window = (size, (page-1)*size) if isinstance(page, int) else None
    with ledger.get_db() as db:
        db.execute("BEGIN")
        total = db.execute("SELECT COUNT(*) FROM v093_trades WHERE status!='ACTIVE'").fetchone()[0]
        rows = list_v093_trades(closed_only=True, include_marks=False, window=window)
    return {"trades": rows, "total": total, "page_size": size}


@app.get("/api/v093/trades/history/stream")
async def history_stream():
    async def events():
        while not ENGINE_RUNTIME["shutting_down"]:
            changed = app.state.history_changed
            yield f"data: {app.state.history_version}\n\n"
            try:
                await asyncio.wait_for(changed.wait(), 12)
            except TimeoutError:
                pass
    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control":"no-cache", "X-Accel-Buffering":"no"})


@app.get("/api/v961/history/export")
def history_export(start_ms: int = 0, end_ms: int = 2**63 - 1):
    output = io.StringIO()
    columns = ["trade_id", "symbol", "direction", "opened_at_ms", "closed_at_ms", "status",
               "entry_price", "gross_realized_pnl", "entry_fee", "exit_fees", "net_realized_pnl"]
    writer = csv.DictWriter(output, columns, extrasaction="ignore")
    writer.writeheader()
    for trade in list_v093_trades(closed_only=True, include_marks=False):
        stamp = trade.get("closed_at_ms")
        if stamp is not None and start_ms <= stamp <= end_ms:
            writer.writerow(trade)
    return StreamingResponse(iter((output.getvalue(),)), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="mcore-v0971-history.csv"'})



def _overview_trade_summary(trade):
    events = trade.get("events") or []
    closed_at = trade.get("closed_at_ms")
    final_event = next(
        (e for e in reversed(events)
         if e.get("event_type") in ("STOP_LOSS", "MANUAL_CLOSE", "TRADE_CLOSED", "FALLBACK_STOP_TOUCH")),
        None,
    )
    exit_price = None
    if final_event and final_event.get("price") is not None:
        exit_price = float(final_event["price"])
    elif final_event and final_event.get("event_type") == "TRADE_CLOSED":
        # TP-only closures record the actual final fill on the last TP event.
        tp_events = [
            e for e in events
            if str(e.get("event_type") or "").startswith("TP")
            and e.get("price") is not None
            and (closed_at is None or int(e.get("timestamp_ms") or 0) <= int(closed_at))
        ]
        if tp_events:
            exit_price = float(tp_events[-1]["price"])

    pnl = float(trade.get("realized_pnl") or 0)
    margin = float(trade.get("margin_usd") or 0)
    opened = trade.get("opened_at_ms")
    duration = max(0, int(closed_at) - int(opened)) if closed_at and opened else None
    return {
        "trade_id": trade.get("trade_id"),
        "symbol": trade.get("symbol"),
        "direction": trade.get("direction"),
        "entry_price": trade.get("entry_price"),
        "exit_price": exit_price,
        "realized_pnl_usd": pnl,
        "return_on_margin_percent": (pnl / margin * 100.0) if margin > 0 else None,
        "margin_usd": margin,
        "opened_at_ms": opened,
        "closed_at_ms": closed_at,
        "duration_ms": duration,
        "status": trade.get("status"),
    }


def _half_r_exit(trade):
    """Classify the protective stop itself, never a small ordinary loss."""
    if (trade.get("status") != "STOPPED OUT" or trade.get("target_index")
            or float(trade.get("realized_pnl") or 0) >= 0):
        return False
    updates = trade.get("stop_updates") or []
    events = trade.get("events") or []
    if not updates or updates[-1].get("reason") not in ("native_half_r_fee_adjusted_entry", "native_half_r_live_ob"):
        return False
    return (any(e.get("event_type") == "STOP_LOSS" for e in events)
            and not any(e.get("event_type") == "TP1" for e in events))


def _profit_lock_exit(trade):
    """Only stop fills before TP1, including reconstructed fills and adverse gaps."""
    from app.trading.native_execution import LOCK_REASON
    if trade.get("status") != "STOPPED OUT" or trade.get("target_index"):
        return False
    events = trade.get("events") or []
    return (any(e.get("event_type") == "STOP_LOSS" and
                (e.get("details") or {}).get("reason") == LOCK_REASON for e in events)
            and not any(e.get("event_type") == "TP1" for e in events))


def _native_closed_results(closed, protected, active=()):
    # A TP1 fill resolves the win once, independently of slot release.
    wins = losses = 0
    for t in [*closed, *active]:
        if t["trade_id"] in protected:
            continue
        if t.get("target_index", 0) or any(
                e.get("event_type") == "TP1" for e in t.get("events") or []):
            wins += 1
        elif t.get("status") != "ACTIVE":
            pnl = float(t["realized_pnl"] or 0)
            wins += int(pnl > 0)
            losses += int(pnl < 0)
    return wins, losses, wins + losses


@app.get("/api/v093/overview")
def v093_overview():
    trades = list_v093_trades()
    active = [t for t in trades if t["status"] == "ACTIVE"]
    closed = [t for t in trades if t["status"] != "ACTIVE"]
    realized = sum(float(t["realized_pnl"] or 0) for t in trades)
    unrealized = sum(float(t.get("unrealized_pnl") or 0) for t in active)
    if NATIVE:
        _, realized, unrealized = account_values()
    margin = sum(float(t["remaining_margin_usd"] if NATIVE else t["margin_usd"] or 0) for t in active)
    open_long = sum(1 for t in active if t.get("direction") == "LONG")
    open_short = sum(1 for t in active if t.get("direction") == "SHORT")

    summaries = [_overview_trade_summary(t) for t in closed]
    tp1_trade_ids = {
        str(t["trade_id"])
        for t in trades
        if any(e.get("event_type") == "TP1" for e in (t.get("events") or []))
    }
    wins = sum(
        1 for t in trades
        if str(t["trade_id"]) in tp1_trade_ids
        or (t["status"] != "ACTIVE" and float(t.get("realized_pnl") or 0) > 0)
    )
    locked = [float(t["realized_pnl"]) for t in closed if _profit_lock_exit(t)]
    protected = {t["trade_id"]: float(t["realized_pnl"]) for t in closed if _half_r_exit(t)}
    losses = sum(
        1 for t in closed
        if t["trade_id"] not in protected and str(t["trade_id"]) not in tp1_trade_ids
        and float(t.get("realized_pnl") or 0) < 0
    )
    recovery_trades = [trade for trade in trades if trade["management_mode"] == "RECOVERY"]
    recovery_tp = sum(any(event["event_type"] == "RECOVERY_TP" for event in trade["events"])
                      for trade in recovery_trades)
    recovery_loss = sum(any(event["event_type"] == "RECOVERY_HARD_LOSS" for event in trade["events"])
                        for trade in recovery_trades)
    recovery_closed = sum(trade["status"] != "ACTIVE" for trade in recovery_trades)
    performance_total = wins + losses
    if NATIVE:
        wins, losses, performance_total = _native_closed_results(closed, protected, active)
    best = max(summaries, key=lambda t: t["realized_pnl_usd"]) if summaries else None
    worst = min(summaries, key=lambda t: t["realized_pnl_usd"]) if summaries else None

    now_ms = time.time_ns() // 1_000_000
    with get_db() as db:
        slots = btc_snapshot(db, now_ms)
        activated = db.execute(
            "SELECT value FROM trading_meta WHERE key=?", (f"activated_at_ms:{STRATEGY_REVISION}",)
        ).fetchone()[0]
        from app.exchange.toobit import stable_base
        setup_counts = {"waiting": {"LONG": 0, "SHORT": 0}, "approved": {"LONG": 0, "SHORT": 0}}
        for symbol, direction, status, confirmed in db.execute(
            """SELECT symbol,direction,status,retest_confirmed_at_ms FROM ob_setups
               WHERE status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')
               AND created_at_ms>?""", (now_ms - ledger.SETUP_TTL_MS,)
        ):
            if not stable_base(symbol):
                approved = status == "WAITING_1M_RETEST" and confirmed is not None
                setup_counts["approved" if approved else "waiting"][direction] += 1
        comparison = db.execute(
            "SELECT value FROM trading_meta WHERE key='tp1_net20_comparison_v1'"
        ).fetchone()
        initial_row = db.execute(
            "SELECT value FROM trading_meta WHERE key='initial_equity'"
        ).fetchone()
        btc_row = db.execute(
            "SELECT COALESCE((SELECT last_price FROM market_tickers WHERE symbol='BTC-SWAP-USDT' AND price_received_at_ms>=? ORDER BY updated_at_ms DESC LIMIT 1), (SELECT close FROM candles WHERE symbol LIKE 'BTC%' AND interval='1m' ORDER BY timestamp DESC LIMIT 1))",
            (int(time.time()*1000)-30_000,)
        ).fetchone()

    initial = float(initial_row[0]) if initial_row else 1000.0
    return {
        "strategy_revision": STRATEGY_REVISION,
        "strategy_improvement_at_ms": int(activated),
        "tp1_net20_comparison": json.loads(comparison[0]) if comparison else None,
        "setup_score_minimums": {
            "raw_ob": SIGNAL_MIN_OB_SCORE,
            "direction": SIGNAL_MIN_DIRECTION_SCORE,
            "combined": SIGNAL_MIN_TOTAL_SCORE,
        },
        "btc_sma_snapshot": slots,
        "slot_limits": {"LONG": slots["long_slots"], "SHORT": slots["short_slots"]},
        "active_long_trades": sum(t["direction"] == "LONG" and not t["capacity_released"] for t in active),
        "active_short_trades": sum(t["direction"] == "SHORT" and not t["capacity_released"] for t in active),
        "initial_equity_usd": initial,
        "equity_usd": initial + realized + unrealized,
        "realized_pnl_usd": realized,
        "unrealized_pnl_usd": unrealized,
        "active_trades": sum(1 for t in active if not t.get("capacity_released")),
        "active_positions": len(active),
        "open_long": open_long,
        "open_short": open_short,
        "btc_price": float(btc_row[0]) if btc_row and btc_row[0] is not None else None,
        "active_margin_usd": margin,
        "waiting_setups": sum(sum(side.values()) for side in setup_counts.values()),
        "setup_counts": setup_counts,
        "total_long": sum(t.get("direction") == "LONG" for t in trades),
        "total_short": sum(t.get("direction") == "SHORT" for t in trades),
        "closed_trades": len(closed),
        "win_rate_percent": (wins / performance_total * 100.0) if performance_total else 0.0,
        "recovery": {
            "total_trades": len(recovery_trades), "successful_exits": recovery_tp,
            "hard_loss_exits": recovery_loss,
            "win_rate_percent": 100.0 * recovery_tp / recovery_closed if recovery_closed else 0.0,
            "realized_net_pnl_usd": sum(trade["net_realized_pnl"] for trade in recovery_trades),
            "fees_usd": sum(trade["total_fees"] for trade in recovery_trades),
        },
        "profit_lock_exits": len(locked),
        "profit_lock_pnl_usd": sum(locked),
        "half_r_exits": len(protected),
        "half_r_pnl_usd": sum(protected.values()),
        "winning_trades": wins,
        "losing_trades": losses,
        "best_trade": best,
        "worst_trade": worst,
    }


@app.get("/api/v093/equity-live")
def v093_equity_live():
    now = time.time_ns() // 1_000_000
    with get_db() as db:
        rows=db.execute("""SELECT timestamp_ms,initial_equity_usd,equity_usd,
            realized_pnl_usd,unrealized_pnl_usd,change_percent
            FROM v093_equity_snapshots ORDER BY timestamp_ms DESC LIMIT 2""").fetchall()
        from app.trading.breadth import snapshot
        breadth = snapshot(db,now) if NATIVE else None
    return {"breadth":breadth,"snapshots":[dict(row,hour_start_ms=row["timestamp_ms"]) for row in reversed(rows)],
            "current_hour_ms":now//3_600_000*3_600_000,
            "server_ms":now}


@app.get("/api/v093/equity-history")
def v093_equity_history():
    with get_db() as db:
        cutoff_row = db.execute("SELECT value FROM trading_meta WHERE key=?",
                                (RECONSTRUCTED_EQUITY_CUTOFF_KEY,)).fetchone()
        rows = db.execute(
            """SELECT key,value FROM trading_meta
               WHERE key='activated_at_ms' OR key LIKE 'activated_at_ms:%'
               ORDER BY CAST(value AS INTEGER), key"""
        ).fetchall()
    cutoff = int(cutoff_row[0]) if cutoff_row else None
    from app.trading.strategy_markers import snapshot_release

    activations = []
    for row in rows:
        revision = row["key"].partition(":")[2] or BASE_STRATEGY_REVISION
        label = snapshot_release(revision) if NATIVE else revision
        if label:
            activations.append({"strategy_revision": label, "activated_at_ms": int(row["value"])})
    return {
        "snapshots": [dict(row, hour_start_ms=row["timestamp_ms"],
                           reconstructed=cutoff is not None and row["timestamp_ms"] <= cutoff)
                      for row in list_equity_snapshots()],
        "activations": activations,
    }


@app.post("/api/v093/trades/{trade_id}/close")
def v093_manual_close(trade_id: str, payload: dict):
    try:
        if NATIVE:
            engine = ENGINE_RUNTIME["engine"]
            return close_v093_trade(trade_id, 0, 0, live=engine.live_prices if engine else None)
        return close_v093_trade(trade_id, float(payload.get("exit_price")), int(time.time() * 1000))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/")
def dashboard():
    return FileResponse("app/web/index.html")


