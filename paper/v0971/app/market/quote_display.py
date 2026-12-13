"""Public last-price feed for the dashboard, independent of paper execution."""
import asyncio
from contextlib import asynccontextmanager
import json
import logging
from math import isfinite
import ssl
import time

import certifi
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse
import websockets

from app.exchange.toobit_ws import WS_URL
from app.market.live_prices import LivePrices

logger = logging.getLogger(__name__)


async def read_quotes(prices):
    tls = ssl.create_default_context(cafile=certifi.where())
    delay = 1
    while True:
        try:
            async with websockets.connect(
                WS_URL, ping_interval=20, open_timeout=10, close_timeout=3,
                ssl=tls, max_size=8 * 1024 * 1024,
            ) as socket:
                await socket.send('{"topic":"wholeRealTime","event":"sub"}')
                loop = asyncio.get_running_loop()
                next_ping = loop.time() + 25
                while True:
                    if loop.time() >= next_ping:
                        await socket.send(json.dumps({"ping": time.time_ns() // 1_000_000}))
                        next_ping = loop.time() + 25
                    raw = await asyncio.wait_for(socket.recv(), timeout=12)
                    received_ms = time.time_ns() // 1_000_000
                    try:
                        frame = json.loads(raw)
                    except (ValueError, UnicodeError):
                        continue
                    if not isinstance(frame, dict) or frame.get("topic") != "wholeRealTime" or frame.get("f"):
                        continue
                    quotes = parse_quotes(frame, received_ms)
                    if quotes:
                        if not prices.connected:
                            prices.set_connected(True)
                        prices.update(quotes)
                        delay = 1
        except asyncio.CancelledError:
            raise
        except (OSError, TimeoutError, websockets.WebSocketException):
            logger.warning("Dashboard quote feed disconnected", exc_info=True)
        finally:
            prices.set_connected(False)
        await asyncio.sleep(delay)
        delay = min(30, delay * 2)


def parse_quotes(frame, received_ms):
    rows = frame.get("data")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return {}
    quotes = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = row.get("s")
        if not isinstance(symbol, str) or not symbol:
            continue
        try:
            price = float(row.get("c"))
            event_ms = int(row.get("E") or frame.get("sendTime") or 0) or None
        except (TypeError, ValueError, OverflowError):
            continue
        if not isfinite(price) or price <= 0:
            continue
        previous = quotes.get(symbol)
        if previous and previous[1] is not None and (event_ms is None or event_ms < previous[1]):
            continue
        quotes[symbol] = (price, event_ms, received_ms)
    return quotes


@asynccontextmanager
async def lifespan(app):
    app.state.prices = LivePrices(coalesce_seconds=0.010)
    task = asyncio.create_task(read_quotes(app.state.prices))
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


app = FastAPI(lifespan=lifespan)


@app.get("/api/market/prices/stream")
async def market_prices(symbols: str = Query(max_length=16_384)):
    requested = frozenset(symbols.split(","))
    if len(requested) > 600:
        raise HTTPException(400, "Too many symbols")

    async def events():
        async for frame in app.state.prices.frames(requested):
            yield f"data: {json.dumps(frame, separators=(',', ':'))}\n\n"

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store, no-transform"},
    )
