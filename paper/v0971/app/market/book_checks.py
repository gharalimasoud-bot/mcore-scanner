"""Public snapshot checks. Never enqueue a price or refresh an execution clock."""
import asyncio
import math
import time


def clock():
    return time.time_ns() // 1_000_000


def snapshot(symbol, ticker, depth, now):
    if len(ticker) != 1 or ticker[0]["s"] != symbol:
        raise ValueError("unexpected ticker")
    row = ticker[0]
    pair = float(row["b"]), float(row["a"])
    stamps = int(row["t"]), int(depth["t"])
    if not (0 < pair[0] <= pair[1] < math.inf and 0 < min(stamps) <= max(stamps) <= now
            and pair == (float(depth["b"][0][0]), float(depth["a"][0][0]))
            and all(0 < float(q) < math.inf for q in
                    (row["bq"], row["aq"], depth["b"][0][1], depth["a"][0][1]))):
        raise ValueError("inconsistent depth")
    return (*pair, min(stamps), now)


async def verify(engine, symbol):
    live = engine.live_prices
    generation = live.generation
    prior = live.books.get(symbol)
    started = clock()
    ticker = await engine.api.get("/quote/v1/ticker/bookTicker", {"symbol": symbol})
    depth = await engine.api.get("/quote/v1/depth", {"symbol": symbol, "limit": 5})
    now = clock()
    if (generation != live.generation or not live.connected or live.books.get(symbol) is not prior
            or not 0 <= now-started <= 1500 or not 0 <= now-live.feed_ms < 3000):
        return
    try:
        book = snapshot(symbol, ticker, depth, now)
        if book[2] < live.watermark.get(symbol, 0):
            raise ValueError("older snapshot")
    except (ValueError, KeyError, TypeError, IndexError, OverflowError):
        live.invalidate(symbol)
        return
    old = live.verified.get(symbol) or prior
    if old and old[:2] != book[:2]:
        # Break crossing continuity. Require another independent observation.
        live.invalidate(symbol)
        live.watermark[symbol] = book[2]
        return
    live.verified[symbol] = book
    live.watermark[symbol] = book[2]
    live.marks[symbol] = book
    live.book_changed()


async def monitor(engine, priorities):
    live = engine.live_prices
    attempts = {}
    while engine.running:
        await asyncio.sleep(.25)
        now = clock()
        if not live.connected or not 0 <= now-live.feed_ms < 3000:
            continue
        try:
            active, waiting = await asyncio.to_thread(priorities)
            focus = active | waiting
            candidates = (focus | set(live.viewers)) & engine.native_quote_symbols
            due = [s for s in candidates if now-attempts.get(s, 0) >= 2500
                   and now-max(live.books.get(s, (0,)*4)[2], live.verified.get(s, (0,)*4)[3]) >= 2000]
            if due:
                # Up to three pairs per round, with active positions first.
                batch = sorted(due, key=lambda s: (s not in active, s not in focus, attempts.get(s, 0), s))[:3]
                attempts.update(dict.fromkeys(batch, now))
                results = await asyncio.gather(*(asyncio.wait_for(verify(engine, s), 1.6)
                                                 for s in batch), return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        raise result
        except Exception as exc:
            # Shared ToobitClient enforces Retry-After. A failure never renews a lease.
            engine.check_errors += 1
            engine.last_check_error = type(exc).__name__
            await asyncio.sleep(1)
