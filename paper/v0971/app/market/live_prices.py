"""Loop-owned latest quotes. Slow consumers skip superseded prices."""
import asyncio
import time

STALE_MS = 10_000
COALESCE_SECONDS = 0.025


class LivePrices:
    def __init__(self, coalesce_seconds=COALESCE_SECONDS):
        self.coalesce_seconds = coalesce_seconds
        self.quotes = {}
        self.connected = False
        self.changed = asyncio.Event()

    def notify(self):
        changed, self.changed = self.changed, asyncio.Event()
        changed.set()

    def set_connected(self, connected):
        self.connected = connected
        self.quotes.clear()
        self.notify()

    def update(self, quotes):
        changed = False
        for symbol, quote in quotes.items():
            previous = self.quotes.get(symbol)
            venue = quote[1]
            if previous and venue is not None and previous[1] is not None and venue < previous[1]:
                continue
            self.quotes[symbol] = quote
            changed = True
        if changed:
            self.notify()

    async def frames(self, symbols):
        previous = {}
        was_connected = None
        last_sent = 0
        while True:
            changed = self.changed
            now = time.time_ns() // 1_000_000
            current = {
                symbol: quote for symbol in symbols
                if (quote := self.quotes.get(symbol)) is not None
                and now - quote[2] <= STALE_MS
                and (quote[1] is None or now - quote[1] <= STALE_MS)
            }
            updates = {symbol: quote for symbol, quote in current.items()
                       if quote != previous.get(symbol)}
            updates.update(dict.fromkeys(previous.keys() - current.keys()))
            connected = self.connected
            if updates or connected != was_connected or now - last_sent >= 1_000:
                last_sent = now
                previous, was_connected = current, connected
                sent = time.monotonic()
                yield {"connected": connected, "sent_ms": now, "quotes": updates}
                # Rate-limit bursts, but don't add delay after an idle period.
                # A blocked transport resumes with the latest snapshot.
                remaining = self.coalesce_seconds - (time.monotonic() - sent)
                if remaining > 0:
                    await asyncio.sleep(remaining)
            try:
                await asyncio.wait_for(changed.wait(), timeout=1)
            except TimeoutError:
                pass
