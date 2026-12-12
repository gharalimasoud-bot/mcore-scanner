"""One public Toobit connection and one shared closed-candle scheduler."""
import asyncio
import json
import signal
import sys
import time



class FeedStopped(Exception):
    pass


async def stream(feed, source, duration=None):
    sys.path.insert(0, str(source))
    from app.exchange.toobit import ToobitClient, filter_crypto_contracts
    from app.exchange.toobit_ws import ToobitMarketWebSocket
    from app.market.candles import INTERVAL_MS

    api = ToobitClient()
    queue = asyncio.Queue(maxsize=4096)
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stopping.set)
    loop.add_signal_handler(signal.SIGINT, stopping.set)
    timer = loop.call_later(duration, stopping.set) if duration else None
    feed.db.execute("BEGIN")
    try:
        latest = {}
        if feed.db.execute("SELECT 1 FROM sqlite_schema WHERE name='archived_candle_watermarks'").fetchone():
            latest.update(((symbol, interval), timestamp) for symbol, interval, timestamp in feed.db.execute(
                "SELECT symbol,interval,timestamp FROM archived_candle_watermarks"
            ))
        # Recover the last fetched open on restart, without importing trade state.
        for payload, in feed.db.execute("""SELECT payload FROM observations
            WHERE json_extract(payload,'$.kind')='candles' ORDER BY sequence"""):
            for symbol, interval, rows in json.loads(payload)["series"]:
                if rows:
                    key = (symbol, interval)
                    latest[key] = max(latest.get(key, 0), int(rows[-1][0]))
    finally:
        feed.db.rollback()

    async def put(event):
        if stopping.is_set():
            return
        # Backpressure keeps accepted observations in their arrival order.
        # The dispatcher still applies the existing common tick freshness gate.
        await queue.put({"received_ns": time.time_ns(), **event})

    async def clock():
        while True:
            timestamp = int((await api.server_time())["serverTime"])
            await put({"kind": "clock", "timestamp": timestamp})
            await asyncio.sleep(5)

    contracts = []
    venue_rows = []

    async def refresh_contracts():
        nonlocal contracts, venue_rows
        venue = await api.exchange_info()
        venue_rows = venue["contracts"]
        contracts = sorted([
            {"symbol": contract["symbol"], "price_tick": next((
                item.get("tickSize") for item in contract.get("filters", [])
                if item.get("filterType") == "PRICE_FILTER"), None)}
            for contract in filter_crypto_contracts(venue)
        ], key=lambda x: x["symbol"])
        if not contracts:
            raise RuntimeError("No contracts in public market metadata")
        await put({"kind": "contracts", "contracts": contracts, "venue_contracts": venue_rows})

    await refresh_contracts()
    symbols = lambda: [item["symbol"] for item in contracts]

    async def websocket_event(payload):
        if payload.get("topic") != "wholeRealTime" or not isinstance(payload.get("data"), dict):
            return
        tick = payload["data"]
        try:
            received_ns = time.time_ns()
            event = {"received_ns": received_ns, "kind": "tick", "symbol": str(tick["s"]), "price": float(tick["c"]),
                     "timestamp": int(tick["E"]), "observed": received_ns // 1_000_000}
        except (ValueError, KeyError, TypeError):
            return
        if not event["symbol"].endswith("-SWAP-USDT"):
            return
        await put(event)

    async def candles():
        while True:
            now = int((await api.server_time())["serverTime"])
            requests = [(symbol, interval) for interval in INTERVAL_MS for symbol in symbols()
                        if latest.get((symbol, interval), -1) < (now // INTERVAL_MS[interval] - 1) * INTERVAL_MS[interval]]

            async def fetch(symbol, interval):
                duration = INTERVAL_MS[interval]
                first = latest.get((symbol, interval))
                rows = await api.klines(symbol, interval, limit=200 if first is None else 1000,
                                       start_time=None if first is None else first + duration,
                                       end_time=now - 1)
                closed = sorted((row for row in rows if int(row[0]) + duration <= now
                                 and (first is None or int(row[0]) > first)), key=lambda row: int(row[0]))
                if closed and first is not None and int(closed[0][0]) != first + duration:
                    raise RuntimeError(f"Unresolved candle gap for {symbol} {interval} after {first}")
                if any(int(b[0]) - int(a[0]) != duration for a, b in zip(closed, closed[1:])):
                    raise RuntimeError(f"Noncontiguous candles for {symbol} {interval}")
                return symbol, interval, closed

            for offset in range(0, len(requests), 20):
                fetched = await asyncio.gather(*(fetch(*item) for item in requests[offset:offset+20]))
                observations = [(symbol, interval, rows) for symbol, interval, rows in fetched if rows]
                if observations:
                    await put({"kind": "candles", "series": observations})
                    for symbol, interval, rows in observations:
                        latest[(symbol, interval)] = int(rows[-1][0])
            await asyncio.sleep(1)

    async def dispatch():
        while True:
            event = await queue.get()
            try:
                # The stamps were validated against a common observer clock.
                # If delivery itself is delayed, all engines discard the tick.
                if event["kind"] == "tick" and time.time_ns() // 1_000_000 - event["timestamp"] > 10_000:
                    continue
                await feed.publish(event)
            finally:
                queue.task_done()

    async def stop_after_drain():
        await stopping.wait()
        try:
            await asyncio.wait_for(queue.join(), 15)
        except TimeoutError:
            pass
        raise FeedStopped

    async def metadata():
        while True:
            await asyncio.sleep(300)
            await refresh_contracts()

    # Public-price stream is common. Closed candles come from the REST scheduler.
    ws = ToobitMarketWebSocket(lambda: [], websocket_event)
    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(ws.run_forever())
            tasks.create_task(clock())
            tasks.create_task(candles())
            tasks.create_task(metadata())
            tasks.create_task(dispatch())
            tasks.create_task(stop_after_drain())
    except* FeedStopped:
        pass
    finally:
        if timer is not None:
            timer.cancel()
        loop.remove_signal_handler(signal.SIGTERM)
        loop.remove_signal_handler(signal.SIGINT)
        ws.stop()
        await api.close()
