import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.market import book_checks as checks
from app.market.live_prices import LivePrices
from app.strategy.native_mode import NATIVE

pytestmark = pytest.mark.skipif(not NATIVE, reason="Native quotes")
S = "SCR-SWAP-USDT"


def setup_engine(monkeypatch):
    live = LivePrices()
    live.books = {}
    live.set_connected(True)
    live.feed_ms = 100000
    live.books[S] = (10, 11, 10001, 10200)
    live.watermark[S] = 10000
    monkeypatch.setattr(checks, "clock", lambda: 100000)
    return SimpleNamespace(live_prices=live, api=SimpleNamespace(get=AsyncMock()))


def replies(bid=10, depth_bid=None, stamp=10000):
    return [[dict(s=S,b=bid,a=11,bq=4,aq=2,t=stamp,E=0)],
            dict(b=[[bid if depth_bid is None else depth_bid,4]],a=[[11,2]],t=stamp)]


def test_verified_silence_does_not_refresh_execution(monkeypatch):
    e = setup_engine(monkeypatch)
    live = e.live_prices
    old = live.books[S]
    e.api.get.side_effect = replies()*2
    for _ in range(2):
        asyncio.run(checks.verify(e,S))
        assert live.display_quote(S,100001)[:6] == (10.5,10000,100000,10,11,"mid")
        assert live.books[S] is old
        assert S not in live.changed_at
    assert live.display_quote(S,103001) is None
    live.feed_ms = 105001
    assert live.display_quote(S,105001) is None
    assert live.marks[S][:2] == (10,11)


@pytest.mark.parametrize("bad", [replies(9,10),replies(9,9,99000),replies(stamp=9999),
                                  replies(stamp=100001),replies(0),replies(float("nan"))])
def test_bad_snapshot_breaks_crossing_and_resync_is_display_only(monkeypatch,bad):
    e = setup_engine(monkeypatch)
    e.api.get.side_effect = bad + replies(9,9,99001)
    asyncio.run(checks.verify(e,S))
    live = e.live_prices
    assert not live.books and not live.verified
    asyncio.run(checks.verify(e,S))
    assert live.display_quote(S,100001)[3:5] == (9,11)
    assert not live.books
    live.set_connected(False)
    assert live.display_quote(S,100001) is None and live.marks[S][0] == 9


def test_reconnect_during_snapshot(monkeypatch):
    e = setup_engine(monkeypatch)
    async def get(path,params):
        e.live_prices.set_connected(False)
        e.live_prices.set_connected(True)
        e.live_prices.feed_ms = 100000
        return replies()[int("depth" in path)]
    e.api.get = get
    asyncio.run(checks.verify(e,S))
    assert not e.live_prices.verified


def test_fifo_duplicate_reordered_and_heartbeat():
    from app.market.data_engine import DataEngine
    async def run():
        e = DataEngine()
        try:
            e.native_quote_symbols = {S}
            e._on_ws_connection(True)
            t = time.time_ns()//1000000 - 20
            for event,stamp,bid in [(t,t-2,10),(t,t-2,10),(t+1,t-2,10),(t+2,t-3,9),(t-1,t-1,8),(t+5,t+4,10)]:
                await e._on_ws_message(dict(topic="wholeBookTicker",data=dict(s=S,E=event,t=stamp,b=bid,a=11)))
            await e._on_ws_message(dict(pong=t+10))
            assert e.execution_queue.qsize() == 1
            assert e.execution_books[S][:3] == (10,11,t)
            e._on_ws_connection(False)
            assert not e.execution_books and e.live_prices.marks[S][0] == 10
        finally:
            e.execution_pool.shutdown()
            await e.api.close()
    asyncio.run(run())


@pytest.mark.parametrize("direction,price", [("LONG",10),("SHORT",11)])
def test_offline_pnl_uses_retained_side(monkeypatch,direction,price):
    from app import main
    e = setup_engine(monkeypatch)
    e.live_prices.marks.update(e.live_prices.books)
    e.live_prices.set_connected(False)
    monkeypatch.setitem(main.ENGINE_RUNTIME,"engine",e)
    monkeypatch.setattr(main,"list_v093_trades",lambda *a,**kw:[dict(symbol=S,direction=direction,
                      entry_price=10.5,remaining_quantity=3,margin_usd=2)])
    row = main.v093_active_trades()["trades"][0]
    assert row["current_price_source"].startswith("last_known_")
    assert row["current_price"] == price
    assert row["unrealized_pnl"] == pytest.approx((-0.5-price*main.FEE_RATE)*3)


def test_sse_verification_expires_even_with_other_traffic(monkeypatch):
    e = setup_engine(monkeypatch)
    live = e.live_prices
    e.api.get.side_effect = replies()
    monkeypatch.setattr(time, "time_ns", lambda: 100000 * 1000000)
    async def run():
        await checks.verify(e,S)
        frames = live.frames({S},display=True)
        frame = await anext(frames)
        assert frame["quotes"][S][8] == 100000
        monkeypatch.setattr(time, "time_ns", lambda: 105001 * 1000000)
        live.feed_ms = 105001
        live.book_changed()
        assert (await anext(frames))["quotes"] == {S:None}
        await frames.aclose()
    asyncio.run(run())


@pytest.mark.parametrize("first,states", [
    ({"topic":"wholeBookTicker","data":{"s":S}},[False]),
    ({"topic":"wholeBookTicker","f":True,"data":[]},[True,False])])
def test_subscription_failure_invalidates(first,states):
    import json
    from contextlib import asynccontextmanager
    from app.exchange.toobit_ws import ToobitMarketWebSocket
    async def run():
        seen=[]
        ws=ToobitMarketWebSocket(lambda:[],AsyncMock(),seen.append)
        socket=SimpleNamespace(send=AsyncMock())
        async def recv():
            if not seen:
                return json.dumps(first)
            return json.dumps({"code":400,"error":"subscription rejected"})
        socket.recv=recv
        @asynccontextmanager
        async def stream():
            try:
                yield socket
            finally:
                ws.running=False
        ws._market_socket=stream
        await ws.run_forever()
        assert seen==states and not ws.connected
    asyncio.run(run())
