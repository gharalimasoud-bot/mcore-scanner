"""Durably order one market feed and require matching acknowledgements from all four v0.97 engines."""
import argparse
import asyncio
import hashlib
import json
import math
import sqlite3
import sys
from pathlib import Path


PROFILES = ("main", "lab-a", "lab-b", "lab-c")


def canonical(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)


class Feed:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS observations
                        (sequence INTEGER PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL,
                         acknowledged INTEGER NOT NULL DEFAULT 0)""")
        self.db.commit()
        self.processes = []
        self.prices = {}

    async def start(self, roots):
        self.processes = await asyncio.gather(*[
            asyncio.create_subprocess_exec(
                sys.executable, str(Path(__file__).with_name("worker.py")), variant, str(root),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            ) for variant, root in roots.items()
        ])
        hello = await self._receive()
        if tuple(h["variant"] for h in hello) != tuple(roots):
            raise RuntimeError("Unexpected paper worker profiles")
        if len({Path(h["database"]).resolve() for h in hello}) != len(roots):
            raise RuntimeError("Paper DBs must have distinct paths")
        latest = self.db.execute("""SELECT sequence,digest,acknowledged
            FROM observations ORDER BY sequence DESC LIMIT 1""").fetchone()
        self.sequence, self.digest = latest[:2] if latest else (0, None)
        if any((h["sequence"], h["digest"]) != (self.sequence, self.digest) for h in hello):
            raise RuntimeError("Feed and engine checkpoints differ; inspect paper state before resuming")
        if latest and not latest[2]:
            # Each worker commits its receipt only after applying the event.
            # Unanimous durable receipts resolve a lost dispatcher acknowledgment.
            self.db.execute("UPDATE observations SET acknowledged=1 WHERE sequence=?", (self.sequence,))
            self.db.commit()
        # Warm the per-symbol ordering watermark after a clean restart.
        for payload, in self.db.execute("""SELECT payload FROM observations
            WHERE json_extract(payload,'$.kind')='tick' ORDER BY sequence DESC LIMIT 10000"""):
            tick = json.loads(payload)
            self.prices.setdefault(tick["symbol"], tick["timestamp"])

    async def _receive(self):
        lines = await asyncio.wait_for(
            asyncio.gather(*(process.stdout.readline() for process in self.processes)), 180)
        if any(not line for line in lines):
            raise RuntimeError("A paper worker stopped during feed delivery")
        return [json.loads(line) for line in lines]

    async def publish(self, event):
        if event["kind"] == "tick":
            stamp = event["timestamp"]
            if (not math.isfinite(event["price"]) or event["price"] <= 0
                or not 0 <= event["observed"] - stamp <= 10_000
                or stamp <= self.prices.get(event["symbol"], -1)):
                return False
            self.prices[event["symbol"]] = stamp
        payload = canonical(event)
        sequence = self.sequence + 1
        digest = hashlib.sha256(((self.digest or "") + payload).encode()).hexdigest()
        self.db.execute("INSERT INTO observations VALUES(?,?,?,0)", (sequence, digest, payload))
        self.db.commit()
        # The journal payload is already canonical. Reuse its exact bytes for
        # worker delivery and preserve the original sorted envelope key order.
        line = f'{{"digest":"{digest}","observation":{payload},"sequence":{sequence}}}\n'.encode()
        for process in self.processes:
            process.stdin.write(line)
        await asyncio.gather(*(process.stdin.drain() for process in self.processes))
        result = await self._receive()
        if result != [{"sequence": sequence, "digest": digest}] * len(self.processes):
            raise RuntimeError(f"Paper feed acknowledgment mismatch at sequence {sequence}")
        self.db.execute("UPDATE observations SET acknowledged=1 WHERE sequence=?", (sequence,))
        self.db.commit()
        self.sequence, self.digest = sequence, digest
        return True

    async def close(self):
        for process in self.processes:
            process.stdin.close()
        if self.processes:
            try:
                await asyncio.wait_for(asyncio.gather(*(p.wait() for p in self.processes)), 15)
            except TimeoutError:
                for process in self.processes:
                    if process.returncode is None:
                        process.terminate()
                await asyncio.gather(*(p.wait() for p in self.processes))
        self.db.close()


async def run(args):
    import fcntl
    roots = {name: (args.accounts / name).resolve() for name in PROFILES}
    if len(set(roots.values())) != len(PROFILES):
        raise ValueError("The paper engines require separate working directories")
    lock_path = args.journal.with_suffix(".lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        feed = Feed(args.journal)
        try:
            await feed.start(roots)
            if args.live:
                from producer import stream
                await stream(feed, roots["lab-c"], duration=args.smoke_seconds)
            else:
                with args.capture.open() as capture:
                    for line in capture:
                        await feed.publish(json.loads(line))
                print(canonical({"sequence": feed.sequence, "digest": feed.digest}))
        finally:
            await feed.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--capture", type=Path)
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--smoke-seconds", type=float)
    asyncio.run(run(parser.parse_args()))
