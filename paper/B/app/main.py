import asyncio
import json
import logging
import os
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse

from app.core import database
from app.core.database import init_db, get_db
from app.web import equity_history
from app.market.data_engine import DataEngine
from app.signals.evaluation_repository import init_evaluation_table, get_recent_evaluations
from app.trading.v093_service import (
    init_v093_schema, list_v093_setups, list_v093_setup_history, list_v093_trades,
    close_v093_trade,
)
from app.watchlist.service import get_watchlist, search_watchlist
from app.trading.paper_risk import BTC_SYMBOL, FEE_RATE, btc_intervals, slot_allocation
from app.strategy.ob_hybrid import net_pnl
from app.web.history_export import history_export
from app.web.feed_view import main_market_prices, recent_mark

logger = logging.getLogger("mcore.engine.lifecycle")
app = FastAPI(title="M-CORE v0.97", version="0.97")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
ENGINE_RUNTIME = {"engine": None, "task": None, "shutting_down": False}
HISTORY_PAGE_SIZE = 20
app.add_api_route("/api/v961/history/export", history_export, methods=["GET"])
app.add_api_route("/api/v096/history/export", history_export, methods=["GET"], include_in_schema=False)

if Path(__file__).with_name("web").joinpath("chart.py").is_file():
    from app.web.chart import chart_data, chart_enabled, chart_library, chart_page, chart_script

    app.add_api_route("/chart", chart_page, methods=["GET"])
    app.add_api_route("/chart/lightweight-charts-5.2.0.js", chart_library, methods=["GET"])
    app.add_api_route("/chart/chart.js", chart_script, methods=["GET"])
    app.add_api_route("/api/chart/{kind}/{key}", chart_data, methods=["GET"])
else:
    def chart_enabled():
        return False


async def engine_supervisor():
    while not ENGINE_RUNTIME["shutting_down"]:
        engine = DataEngine()
        ENGINE_RUNTIME["engine"] = engine
        try:
            logger.info("Starting M-CORE v0.97 data engine")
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


@app.on_event("startup")
async def startup():
    if os.environ.get("MCORE_PAPER_SHARED_FEED") == "1":
        with get_db() as db:
            db.execute("SELECT value FROM trading_meta WHERE key='initial_equity'").fetchone()
        return
    init_db()
    init_evaluation_table()
    init_v093_schema()
    ENGINE_RUNTIME["shutting_down"] = False
    ENGINE_RUNTIME["task"] = asyncio.create_task(engine_supervisor())
    logger.info("M-CORE v0.97 startup complete; fresh strategy database initialized")


@app.on_event("shutdown")
async def shutdown():
    ENGINE_RUNTIME["shutting_down"] = True
    engine, task = ENGINE_RUNTIME["engine"], ENGINE_RUNTIME["task"]
    if engine:
        engine.running = False
    if task and not task.done():
        await task
    ENGINE_RUNTIME["engine"] = None
    ENGINE_RUNTIME["task"] = None


@app.get("/api/health")
def health():
    with get_db() as db:
        db.execute("SELECT 1").fetchone()
    return {"status": "OK", "service": "M-CORE v0.97"}


@app.get("/api/engine/status")
def engine_status():
    engine, task = ENGINE_RUNTIME["engine"], ENGINE_RUNTIME["task"]
    if os.environ.get("MCORE_PAPER_SHARED_FEED") == "1":
        with get_db() as db:
            count, latest = db.execute("SELECT COUNT(DISTINCT symbol),MAX(timestamp) FROM candles WHERE interval='1m'").fetchone()
        return {"running": latest is not None and time.time() * 1000 - latest < 180_000,
                "contracts": count}
    return {"running": bool(task and not task.done() and engine and engine.running),
            "contracts": len(engine.contracts) if engine else 0}


@app.get("/api/stats")
def stats():
    with get_db() as db:
        eval_count = db.execute("SELECT COUNT(*) FROM signal_evaluations").fetchone()[0]
        symbols_count = db.execute("SELECT COUNT(DISTINCT symbol) FROM signal_evaluations").fetchone()[0]
        candles_count = db.execute("SELECT COUNT(*) FROM candles").fetchone()[0]
    return {"evaluations": eval_count, "evaluated_symbols": symbols_count, "candles": candles_count}


@app.get("/api/evaluations")
def evaluations(symbol: str | None = None, limit: int = Query(default=100, ge=1, le=1000)):
    rows = get_recent_evaluations(symbol=symbol, limit=limit)
    result = []
    for row in rows:
        item = dict(row)
        for field in ("evidence_json", "long_breakdown_json", "short_breakdown_json"):
            try:
                item[field.removesuffix("_json")] = json.loads(item.pop(field))
            except (TypeError, ValueError):
                item[field.removesuffix("_json")] = {}
        result.append(item)
    return {"count": len(result), "evaluations": result}


@app.get("/api/watchlist/search")
def watchlist_search(q: str = Query(min_length=1, max_length=80), limit: int = Query(default=50, ge=1, le=100)):
    symbols = search_watchlist(q, limit)
    return {"count": len(symbols), "symbols": symbols}


@app.get("/api/watchlist")
def watchlist(limit: int = Query(default=600, ge=1, le=1000)):
    symbols = get_watchlist(limit)
    return {"count": len(symbols), "symbols": symbols}


@app.get("/api/v093/setups")
def v093_setups():
    items = list_v093_setups()
    return {"count": len(items), "setups": items}


@app.get("/api/v093/setups/history")
def v093_setup_history(page: int | None = Query(default=None, ge=1)):
    items = list_v093_setup_history()
    return _history_page(items, page, "setups")


@app.get("/api/v093/trades/active")
def v093_active_trades(response: Response):
    trades = list_v093_trades("ACTIVE")
    response.headers["Cache-Control"] = "no-store"
    prices = main_market_prices({trade["symbol"] for trade in trades})
    published_ns = time.time_ns()
    for trade in trades:
        quantity = trade["initial_quantity"]
        trade["remaining_margin_usd"] = trade["margin_usd"] * trade["remaining_quantity"] / quantity if quantity else 0
        mark = prices.get(trade["symbol"])
        if mark is not None:
            mark["age_ms"] = published_ns // 1_000_000 - mark["venue_ms"]
            trade["market_price"] = mark
            trade["market_unrealized_pnl"] = net_pnl(
                trade["entry_price"], mark["price"], trade["direction"],
                trade["remaining_quantity"], FEE_RATE,
            )
    return {"trades": trades, "published_ns": str(published_ns)}


@app.get("/api/v093/trades/history")
def v093_trade_history(page: int | None = Query(default=None, ge=1)):
    trades = [t for t in list_v093_trades() if t["status"] != "ACTIVE"]
    return _history_page(trades, page, "trades")


def _history_page(items, page, key):
    if page is None:
        return {key: items, "count": len(items)}
    start = (page - 1) * HISTORY_PAGE_SIZE
    return {key: items[start:start + HISTORY_PAGE_SIZE], "total": len(items), "page_size": HISTORY_PAGE_SIZE}


def _overview_trade_summary(trade):
    events = trade.get("events") or []
    closed_at = trade.get("closed_at_ms")
    final_event = next(
        (e for e in reversed(events)
         if e.get("event_type") in ("STOP_LOSS", "MANUAL_CLOSE", "TRADE_CLOSED",
                                    "HARD_LOSS", "FALLBACK_STOP_TOUCH")),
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


@app.get("/api/v093/overview")
def v093_overview():
    trades = list_v093_trades()
    active = [t for t in trades if t["status"] == "ACTIVE"]
    closed = [t for t in trades if t["status"] != "ACTIVE"]
    realized = sum(float(t["realized_pnl"] or 0) for t in trades)
    unrealized = sum(float(t.get("unrealized_pnl") or 0) for t in active)
    margin = sum(float(t["margin_usd"] or 0) for t in active)

    summaries = [_overview_trade_summary(t) for t in closed]
    wins = sum(1 for t in summaries if t["realized_pnl_usd"] > 0)
    losses = sum(1 for t in summaries if t["realized_pnl_usd"] < 0)
    best = max(summaries, key=lambda t: t["realized_pnl_usd"]) if summaries else None
    worst = min(summaries, key=lambda t: t["realized_pnl_usd"]) if summaries else None

    with get_db() as db:
        waiting = db.execute(
            "SELECT COUNT(*) FROM ob_setups WHERE status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')"
        ).fetchone()[0]
        initial_row = db.execute(
            "SELECT value FROM trading_meta WHERE key='initial_equity'"
        ).fetchone()

        now = time.time_ns() // 1_000_000
        intervals = btc_intervals(db, now, recent_mark)
        btc = db.execute("SELECT close FROM candles WHERE symbol=? AND interval='1m' ORDER BY timestamp DESC LIMIT 1",
                         (BTC_SYMBOL,)).fetchone()

    allocation = slot_allocation(intervals)
    long_count = sum(t["direction"] == "LONG" for t in active)
    short_count = len(active) - long_count
    long_slots, short_slots = allocation["long_slots"], allocation["short_slots"]
    initial = float(initial_row[0]) if initial_row else 1000.0
    return {
        "strategy_revision": "v0.97",
        "btc_sma_snapshot": {"symbol": BTC_SYMBOL, "intervals": intervals, **allocation},
        "btc_price": recent_mark(BTC_SYMBOL, now) or (btc[0] if btc else None),
        "slot_limits": {"LONG": long_slots, "SHORT": short_slots},
        "open_long": long_count, "open_short": short_count,
        "active_long_slots": long_count, "active_short_slots": short_count,
        "capacity_status": {
            "remaining": {"long": max(0, long_slots - long_count), "short": max(0, short_slots - short_count)},
            "excess": {"long": max(0, long_count - long_slots), "short": max(0, short_count - short_slots)},
        },
        "initial_equity_usd": initial,
        "equity_usd": initial + realized + unrealized,
        "realized_pnl_usd": realized,
        "unrealized_pnl_usd": unrealized,
        "active_trades": len(active),
        "active_positions": len(active),
        "active_margin_usd": margin,
        "waiting_setups": waiting,
        "closed_trades": len(closed),
        "win_rate_percent": (wins / len(closed) * 100.0) if closed else 0.0,
        "winning_trades": wins,
        "losing_trades": losses,
        "best_trade": best,
        "worst_trade": worst,
    }


@app.get("/api/v093/equity-history")
def v093_equity_history(response: Response, hourly: bool = False):
    response.headers["Cache-Control"] = "no-store"
    account = database.DB_PATH
    return equity_history.history(account, account.with_name(equity_history.FILENAME), hourly=hourly)


@app.post("/api/v093/trades/{trade_id}/close")
def v093_manual_close(trade_id: str, payload: dict):
    try:
        return close_v093_trade(trade_id, float(payload.get("exit_price")), int(time.time() * 1000))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/")
def dashboard():
    path = Path(__file__).with_name("web") / "index.html"
    if chart_enabled():
        markup = path.read_text(encoding="utf-8").replace("const chartEnabled = false;", "const chartEnabled = true;", 1)
        return HTMLResponse(markup)
    return FileResponse(path)


@app.get("/watchlist-guide")
def watchlist_guide():
    return FileResponse("app/web/watchlist-guide.html")


@app.get("/active-trades-guide")
def active_trades_guide():
    return FileResponse("app/web/active-trades-guide.html")
