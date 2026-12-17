"""Public Toobit USDT-M market WebSocket with reconnect and heartbeat.

Streams are public market data only. No order/account endpoints are used.
"""
from __future__ import annotations
import asyncio, json, logging, time, ssl
import certifi
from typing import Callable, Awaitable
import websockets
from app.strategy.native_mode import NATIVE

log = logging.getLogger("mcore.toobit.ws")
WS_URL = "wss://stream.toobit.com/quote/ws/v1"

class ToobitMarketWebSocket:
    def __init__(self, symbols_provider: Callable[[], list[str]], on_message: Callable[[dict], Awaitable[None]], on_connection=None):
        self.symbols_provider = symbols_provider
        self.on_message = on_message
        self.on_connection = on_connection
        self.running = False
        self.connected = False
        self.last_message_ms = None
        self.reconnects = 0
        self.receive_timeouts = 0
        self.heartbeat_errors = 0
        self.last_disconnect_reason = None

    async def run_forever(self):
        self.running = True
        delay = 1
        while self.running:
            try:
                async with websockets.connect(WS_URL, ping_interval=None, open_timeout=10, close_timeout=2, max_size=8*1024*1024, ssl=ssl.create_default_context(cafile=certifi.where())) as ws:
                    self.connected = True
                    if self.on_connection:
                        self.on_connection(True)
                    connected_at = time.monotonic()
                    self.last_message_ms = None
                    await ws.send(json.dumps({"topic":"wholeBookTicker","event":"sub"}))
                    await ws.send(json.dumps({"topic":"wholeRealTime","event":"sub"}))
                    symbols = self.symbols_provider()
                    # The exchange accepts comma-separated symbol lists. Keep each
                    # subscription bounded to avoid oversized frames.
                    for topic in (() if NATIVE else ("kline_1m", "kline_5m")):
                        for i in range(0, len(symbols), 40):
                            await ws.send(json.dumps({"symbol": ",".join(symbols[i:i+40]),
                                "topic":topic,"event":"sub","params":{"binary":"false"}}))
                    heartbeat = asyncio.create_task(self._heartbeat(ws))
                    try:
                        while self.running:
                            if heartbeat.done():
                                heartbeat.result()
                                raise ConnectionError("Heartbeat terminated")
                            try:
                                raw = await asyncio.wait_for(ws.recv(), timeout=45)
                            except asyncio.TimeoutError:
                                self.receive_timeouts += 1
                                raise
                            if time.monotonic()-connected_at>=60:
                                delay=1
                            try:
                                self.last_message_ms = time.time_ns() // 1_000_000
                                payload = json.loads(raw)
                                if isinstance(payload, dict):
                                    await self.on_message(payload)
                            except (json.JSONDecodeError, TypeError, ValueError):
                                log.debug("Ignoring malformed Toobit WS message")
                    finally:
                        self.connected = False
                        if self.on_connection:
                            self.on_connection(False)
                        heartbeat.cancel()
                        await asyncio.gather(heartbeat, return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_disconnect_reason=type(exc).__name__+": "+str(exc)
                if self.running:
                    self.reconnects+=1
                    log.warning("Toobit WS disconnected; retry in %ss: %s",delay,self.last_disconnect_reason)
            finally:
                if self.connected and self.on_connection:
                    self.on_connection(False)
                self.connected = False
            if not self.running:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _heartbeat(self, ws):
        while True:
            await asyncio.sleep(25)
            try:
                await asyncio.wait_for(ws.send(json.dumps({"ping": int(time.time()*1000)})),timeout=5)
            except Exception:
                self.heartbeat_errors+=1
                # Closing unblocks the receiver and triggers a new subscription.
                await ws.close()
                raise

    def stop(self):
        self.running = False
