"""Public Toobit USDT-M market WebSocket with reconnect and heartbeat.

Streams are public market data only. No order/account endpoints are used.
"""
from __future__ import annotations
import asyncio, json, logging, time, ssl
import certifi
import socket
from contextlib import asynccontextmanager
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
        self.startup_delays = []
        self.receive_timeouts = 0
        self.heartbeat_errors = 0
        self.last_disconnect_reason = None

    @staticmethod
    def _connect(**options):
        return websockets.connect(WS_URL, ping_interval=None, open_timeout=10,
            close_timeout=2, max_size=8*1024*1024,
            ssl=ssl.create_default_context(cafile=certifi.where()), **options)

    async def _probe(self, family):
        # Toobit pong contains the venue timestamp, not an echoed client time.
        ws = await self._connect(family=family)
        try:
            await ws.send(json.dumps({"ping": time.time_ns()//1_000_000}))
            raw = await ws.recv()
            received = time.time_ns()/1_000_000
            delay = received - int(json.loads(raw)["pong"])
            if not 0 <= delay < 1500:
                raise ValueError("Invalid heartbeat time")
            return delay, ws
        except BaseException:
            await ws.close()
            raise

    @asynccontextmanager
    async def _market_socket(self):
        # Only probe on cold start. On a disconnect resubscribe immediately
        # through normal dual-stack DNS without waiting for measurements.
        if not NATIVE or self.reconnects:
            async with self._connect() as ws:
                yield ws
            return
        probes = [asyncio.create_task(self._probe(family)) for family in
                  (socket.AF_INET, socket.AF_INET6, socket.AF_UNSPEC)]
        closing = []
        try:
            done, pending = await asyncio.wait(probes, timeout=1.6)
            candidates = [t.result() for t in done if not t.cancelled() and t.exception() is None]
            for t in pending:
                t.cancel()
            if candidates:
                latency, selected = min(candidates, key=lambda pair: pair[0])
                log.info("Startup feed samples (ms): %s; selected %.1f",
                         [round(ms,1) for ms,_ in candidates], latency)
                self.startup_delays = sorted(round(ms,2) for ms,_ in candidates)
                for _, other in candidates:
                    if other is not selected:
                        closing.append(asyncio.create_task(other.close()))
                yield selected
            else:
                async with self._connect() as ws:
                    yield ws
        finally:
            for t in probes:
                if not t.done():
                    t.cancel()
            results = await asyncio.gather(*probes, return_exceptions=True)
            await asyncio.gather(*closing, *(r[1].close() for r in results
                if isinstance(r, tuple)), return_exceptions=True)

    async def run_forever(self):
        self.running = True
        delay = 1
        while self.running:
            try:
                async with self._market_socket() as ws:
                    self.connected = True
                    acknowledged = not NATIVE
                    last_book = time.monotonic()
                    if acknowledged and self.on_connection:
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
                                timeout = 3 - (time.monotonic()-last_book) if NATIVE else 45
                                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                            except asyncio.TimeoutError:
                                self.receive_timeouts += 1
                                raise
                            if time.monotonic()-connected_at>=60:
                                delay=1
                            try:
                                self.last_message_ms = time.time_ns() // 1_000_000
                                payload = json.loads(raw)
                                if NATIVE and isinstance(payload, dict):
                                    if payload.get("error") or payload.get("code") not in (None, 0, "0", 200, "200"):
                                        raise ConnectionError("Toobit subscription error")
                                    if payload.get("topic") == "wholeBookTicker":
                                        if payload.get("f") is True and payload.get("data") == []:
                                            if acknowledged:
                                                raise ConnectionError("Unexpected book resubscription")
                                            acknowledged = True
                                            if self.on_connection:
                                                self.on_connection(True)
                                        elif not acknowledged:
                                            raise ConnectionError("Missing book acknowledgement")
                                        if payload.get("data"):
                                            last_book = time.monotonic()
                                    if not acknowledged:
                                        continue
                                if isinstance(payload, dict):
                                    await self.on_message(payload)
                            except (json.JSONDecodeError, TypeError, ValueError):
                                if NATIVE:
                                    raise ConnectionError("Malformed market stream")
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
