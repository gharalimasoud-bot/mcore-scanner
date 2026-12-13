import asyncio
import time

from app.market.live_prices import LivePrices
from app.market.quote_display import parse_quotes


def test_display_keeps_event_time_distinct_from_socket_receipt():
    quotes = parse_quotes({
        "sendTime": 1100,
        "data": [
            {"s": "BTC", "c": "10", "E": 1000},
            {"s": "BTC", "c": "9", "E": 999},
            {"s": "ETH", "c": "2"},
            {"s": "INVALID", "c": "nan"},
            {"s": "BAD", "c": "2", "E": "bad"},
        ],
    }, 1200)
    assert quotes == {"BTC": (10, 1000, 1200), "ETH": (2, 1100, 1200)}
    assert parse_quotes({"data": {"s": "BTC", "c": 11}}, 1200) == {"BTC": (11, None, 1200)}


def test_display_recovers_with_latest_value_after_consumer_stall():
    async def consume():
        prices = LivePrices(coalesce_seconds=0)
        prices.set_connected(True)
        frames = prices.frames({"BTC"})
        assert (await anext(frames))["connected"]
        now = time.time_ns() // 1_000_000
        prices.update({"BTC": (1, now - 2, now)})
        prices.update({"BTC": (2, now - 1, now)})
        prices.update({"BTC": (3, now - 2, now)})
        assert (await anext(frames))["quotes"] == {"BTC": (2, now - 1, now)}
        prices.set_connected(False)
        assert (await anext(frames))["quotes"] == {"BTC": None}
        prices.set_connected(True)
        prices.update({"BTC": (4, now, now)})
        assert (await anext(frames))["quotes"] == {"BTC": (4, now, now)}
        await frames.aclose()

    asyncio.run(consume())
