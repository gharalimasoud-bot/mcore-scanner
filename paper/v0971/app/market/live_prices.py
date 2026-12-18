"""Loop-owned latest quotes. Slow consumers skip superseded prices."""
import asyncio
import time

STALE_MS = 10_000
COALESCE_SECONDS = 0.025


class LivePrices:
    def __init__(self, coalesce_seconds=COALESCE_SECONDS):
        self.coalesce_seconds = coalesce_seconds
        self.quotes = {}
        self.books = None
        self.generation = 0
        self.display_changed = asyncio.Event()
        self.connected = False
        self.changed = asyncio.Event()

    def book_changed(self):
        if self.display_changed.is_set():
            return
        self.display_changed.set()

    def notify(self):
        self.book_changed()
        changed, self.changed = self.changed, asyncio.Event()
        changed.set()

    def set_connected(self, connected):
        self.connected = connected
        self.quotes.clear()
        self.generation += 1
        if self.books is not None:
            self.books.clear()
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

    def display_quote(self, symbol, now):
        book = self.books.get(symbol)
        if book:
            bid, ask, venue, received = book
            if 0 <= now-venue < 5000 and 0 <= now-received < 5000:
                return (bid+(ask-bid)/2, venue, received, bid, ask, "mid", self.generation)
        last = self.quotes.get(symbol)
        if last and last[1] and 0 <= now-last[1] < STALE_MS and 0 <= now-last[2] < STALE_MS:
            return (*last, None, None, "last", self.generation)

    async def frames(self, symbols, display=False):
        display = display and self.books is not None
        generation = None
        previous = {}
        was_connected = None
        last_sent = 0
        while True:
            if display and self.display_changed.is_set():
                self.display_changed = asyncio.Event()
            changed = self.display_changed if display else self.changed
            now = time.time_ns() // 1_000_000
            current = {} if display else {
                symbol: quote for symbol in symbols
                if (quote := self.quotes.get(symbol)) is not None
                and now - quote[2] <= STALE_MS
                and (quote[1] is None or now - quote[1] <= STALE_MS)
            }
            if display:
                current = {s:q for s in symbols if (q:=self.display_quote(s,now))}
            updates = {symbol: quote for symbol, quote in current.items()
                       if quote != previous.get(symbol)}
            updates.update(dict.fromkeys(previous.keys() - current.keys()))
            connected = self.connected
            if updates or generation != self.generation or connected != was_connected or now - last_sent >= 1_000:
                generation = self.generation
                last_sent = now
                previous, was_connected = current, connected
                sent = time.monotonic()
                yield {**({"generation":generation} if display else {}), "connected": connected, "sent_ms": now, "quotes": updates}
                # Rate-limit bursts, but don't add delay after an idle period.
                # A blocked transport resumes with the latest snapshot.
                remaining = (0.012 if display else self.coalesce_seconds) - (time.monotonic() - sent)
                if remaining > 0:
                    await asyncio.sleep(remaining)
            try:
                await asyncio.wait_for(changed.wait(), timeout=.25 if display else 1)
            except TimeoutError:
                pass
