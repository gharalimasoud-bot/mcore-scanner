"""Journal market observations and deliver them independently to the four paper engines."""
import argparse
import asyncio
from collections import deque
import hashlib
import json
import math
import sqlite3
import sys
import time
from pathlib import Path


MAX_PENDING_BYTES = 512 * 1024**2
PROFILES = ("main", "lab-a", "lab-b", "lab-c")


def canonical(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)


class Feed:
    def __init__(self, path, *, max_lag=100_000, synchronized=False):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS observations (
                sequence INTEGER PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL,
                acknowledged INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS independent_dispatch (
                id INTEGER PRIMARY KEY CHECK(id=1)
            );
        """)
        latest = self.db.execute(
            "SELECT sequence,digest FROM observations ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        self.sequence, self.digest = latest or (0, None)
        self.acknowledged = self.db.execute(
            "SELECT COALESCE(MAX(sequence),0) FROM observations WHERE acknowledged=1"
        ).fetchone()[0]
        self.pending = deque(self.db.execute(
            "SELECT sequence,length(CAST(payload AS BLOB)) FROM observations WHERE sequence>? ORDER BY sequence",
            (self.acknowledged,),
        ))
        self.pending_bytes = sum(size for _, size in self.pending)
        self.journal_commits = {}
        self.max_lag = max_lag
        self.synchronized = synchronized
        self.processes = {}
        self.tasks = {}
        self.checkpoints = dict.fromkeys(PROFILES, 0)
        self.changed = asyncio.Event()
        self.prices = {}

    async def start(self, roots):
        from contextlib import closing
        from storage import ACCOUNTS

        paths = {profile: root / "data" / ACCOUNTS[profile] for profile, root in roots.items()}
        if len({path.resolve() for path in paths.values()}) != len(roots):
            raise RuntimeError("Paper DBs must have distinct paths")
        existing = [path.stat() for path in paths.values() if path.exists()]
        if len({(stat.st_dev, stat.st_ino) for stat in existing}) != len(existing):
            raise RuntimeError("Paper DBs must have distinct files")

        if not self.db.execute("SELECT 1 FROM independent_dispatch").fetchone():
            if self.sequence:
                # The old worker had a separate receipt. Require a fully
                # reconciled legacy tail before trusting it for migration.
                for root in roots.values():
                    path = root / "data" / "feed-progress.sqlite3"
                    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                        if db.execute("SELECT sequence,digest FROM progress").fetchone() != (
                            self.sequence, self.digest
                        ):
                            raise RuntimeError("Legacy feed and engine checkpoints differ")
            with self.db:
                self.db.execute("INSERT INTO independent_dispatch VALUES(1)")
                self.db.execute("UPDATE observations SET acknowledged=1 WHERE sequence=?",
                                (self.sequence,))
            self.acknowledged = self.sequence
            self.pending.clear()
            self.pending_bytes = 0

        for payload, in self.db.execute("""SELECT payload FROM observations
            WHERE json_extract(payload,'$.kind')='tick' ORDER BY sequence DESC LIMIT 10000"""):
            tick = json.loads(payload)
            self.prices.setdefault(tick["symbol"], tick["timestamp"])

        loop = asyncio.get_running_loop()
        ready = {profile: loop.create_future() for profile in roots}
        for profile, root in roots.items():
            self.tasks[profile] = asyncio.create_task(self.deliver(profile, root, paths[profile], ready[profile]))
        await ready["main"]
        if self.synchronized:
            await asyncio.gather(*ready.values())

    async def wait_for(self, predicate):
        while not predicate():
            self.changed.clear()
            await self.changed.wait()

    async def receive(self, process):
        line = await asyncio.wait_for(process.stdout.readline(), 180)
        if not line:
            raise RuntimeError("worker closed its receipt stream")
        return json.loads(line)

    async def stop_worker(self, process):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()

    async def deliver(self, profile, root, path, ready):
        while True:
            process = None
            try:
                process = await asyncio.create_subprocess_exec(
                    sys.executable, str(Path(__file__).with_name("worker.py")), profile, str(root),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                )
                self.processes[profile] = process
                hello = await self.receive(process)
                if hello["variant"] != profile or Path(hello["database"]) != path.resolve():
                    raise RuntimeError("Unexpected paper worker identity")
                sequence = hello["sequence"]
                row = self.db.execute("SELECT digest FROM observations WHERE sequence=?", (sequence,)).fetchone()
                if ((sequence and row != (hello["digest"],)) or
                        (not sequence and (hello["digest"] is not None or self.acknowledged)) or
                        sequence < max(self.acknowledged, self.checkpoints[profile])):
                    raise RuntimeError("Feed and engine checkpoints differ")
                self.advance(profile, sequence)
                if not ready.done():
                    ready.set_result(None)
                while True:
                    await self.wait_for(lambda: self.sequence > sequence)
                    row = self.db.execute("SELECT digest,payload FROM observations WHERE sequence=?",
                                          (sequence + 1,)).fetchone()
                    if not row:
                        raise RuntimeError(f"Missing observation {sequence + 1}")
                    sequence += 1
                    digest, payload = row
                    committed = self.journal_commits.get(sequence)
                    journal_stamp = f',"journal_committed_ns":{committed}' if committed is not None else ""
                    line = f'{{"digest":"{digest}","observation":{payload},"sequence":{sequence}{journal_stamp}}}\n'
                    process.stdin.write(line.encode())
                    await asyncio.wait_for(process.stdin.drain(), 180)
                    if await self.receive(process) != {"sequence": sequence, "digest": digest}:
                        raise RuntimeError(f"Receipt mismatch at sequence {sequence}")
                    self.advance(profile, sequence)
            except Exception as error:
                print(f"{profile}: {error}; restarting paper worker", file=sys.stderr, flush=True)
            finally:
                if process:
                    await self.stop_worker(process)
            await asyncio.sleep(1)

    def advance(self, profile, sequence):
        self.checkpoints[profile] = sequence
        through = min(self.checkpoints.values())
        if through > self.acknowledged:
            with self.db:
                self.db.execute("UPDATE observations SET acknowledged=1 WHERE sequence BETWEEN ? AND ?",
                                (self.acknowledged + 1, through))
            self.acknowledged = through
            while self.pending and self.pending[0][0] <= through:
                sequence, size = self.pending.popleft()
                self.journal_commits.pop(sequence, None)
                self.pending_bytes -= size
        self.changed.set()

    async def publish(self, event):
        estimated_size = len(canonical(event).encode()) + 64
        if estimated_size > MAX_PENDING_BYTES:
            raise ValueError("Observation exceeds the pending journal limit")
        await self.wait_for(lambda: self.sequence - self.acknowledged < self.max_lag
                            and self.pending_bytes + estimated_size <= MAX_PENDING_BYTES)
        if event["kind"] == "tick":
            stamp = event["timestamp"]
            if (not math.isfinite(event["price"]) or event["price"] <= 0
                or not 0 <= event["observed"] - stamp <= 10_000
                or ("received_ns" in event and time.time_ns() // 1_000_000 - stamp > 10_000)
                or stamp <= self.prices.get(event["symbol"], -1)):
                return False
            self.prices[event["symbol"]] = stamp
        if "received_ns" in event:
            event = {**event, "journal_admission_ns": time.time_ns()}
        payload = canonical(event)
        sequence = self.sequence + 1
        digest = hashlib.sha256(((self.digest or "") + payload).encode()).hexdigest()
        with self.db:
            self.db.execute("INSERT INTO observations VALUES(?,?,?,0)", (sequence, digest, payload))
        if "received_ns" in event:
            self.journal_commits[sequence] = time.time_ns()
        self.sequence, self.digest = sequence, digest
        size = len(payload.encode())
        self.pending.append((sequence, size))
        self.pending_bytes += size
        self.changed.set()
        await asyncio.sleep(0)
        if self.synchronized:
            await self.drain()
        return True

    async def drain(self):
        await self.wait_for(lambda: self.acknowledged == self.sequence)

    async def close(self):
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        self.db.close()


async def run(args):
    import fcntl
    roots = {name: (args.accounts / name).resolve() for name in PROFILES}
    if len(set(roots.values())) != len(PROFILES):
        raise ValueError("The paper engines require separate working directories")
    lock_path = args.journal.with_suffix(".lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        feed = Feed(args.journal, max_lag=args.max_lag, synchronized=args.synchronized)
        try:
            await feed.start(roots)
            if args.live:
                from producer import stream
                await stream(feed, roots["lab-c"], duration=args.smoke_seconds)
            else:
                with args.capture.open() as capture:
                    for line in capture:
                        await feed.publish(json.loads(line))
                await asyncio.wait_for(feed.drain(), 180)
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
    parser.add_argument("--max-lag", type=int, default=100_000)
    parser.add_argument("--synchronized", action="store_true",
                        help="wait for all four durable receipts after each append")
    args = parser.parse_args()
    if args.max_lag < 1:
        parser.error("--max-lag must be positive")
    asyncio.run(run(args))
