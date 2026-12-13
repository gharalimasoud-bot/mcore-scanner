"""Journal market observations and deliver them independently to the four paper engines."""
import argparse
import asyncio
from collections import OrderedDict, deque
import hashlib
import json
import math
import sqlite3
import sys
import time
from pathlib import Path


MAX_PENDING_BYTES = 512 * 1024**2
HOT_JOURNAL_ROWS = 8192
HOT_JOURNAL_BYTES = 8 * 1024**2
ACK_DELAY_SECONDS = 0.020
PROFILES = ("main", "lab-a", "lab-b", "lab-c")


def canonical(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)


def is_tick_payload(payload):
    # A tick has only scalar fields. For other observation kinds the root
    # discriminator still controls whether the event can join a transaction.
    return '"kind":"tick"' in payload and json.loads(payload)["kind"] == "tick"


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
        self.hot_rows = OrderedDict()
        self.hot_bytes = 0
        self.published = {profile: asyncio.Event() for profile in PROFILES}
        self.ack_timer = None
        self.ack_due = asyncio.Event()
        self.ack_task = None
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
        self.ack_task = loop.create_task(self.persist_acknowledgements())
        ready = {profile: loop.create_future() for profile in roots}
        for profile, root in roots.items():
            self.tasks[profile] = asyncio.create_task(self.deliver(profile, root, paths[profile], ready[profile]))
        await ready["main"]
        if self.synchronized:
            await asyncio.gather(*ready.values())

    async def wait_for(self, predicate):
        while not predicate():
            if self.ack_task is not None and self.ack_task.done():
                self.ack_task.result()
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
                    while self.sequence <= sequence:
                        self.published[profile].clear()
                        await self.published[profile].wait()
                    batch = self.delivery_batch(sequence)
                    frames = []
                    for index, (sequence, digest, payload, _tick) in enumerate(batch):
                        committed = self.journal_commits.get(sequence)
                        journal_stamp = f',"journal_committed_ns":{committed}' if committed is not None else ""
                        more = ',"batch_more":true' if index + 1 < len(batch) else ""
                        mirror = ',"mirror_tail":true' if sequence == self.sequence else ""
                        frames.append(f'{{"digest":"{digest}","observation":{payload},"sequence":{sequence}{journal_stamp}{more}{mirror}}}\n')
                    process.stdin.write("".join(frames).encode())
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

    def delivery_batch(self, sequence):
        limit = 1 if self.synchronized else 64
        if sequence + 1 in self.hot_rows:
            rows = []
            for number in range(sequence + 1, min(self.sequence, sequence + limit) + 1):
                digest, payload, tick, _size = self.hot_rows[number]
                if rows and not tick:
                    break
                rows.append((number, digest, payload, tick))
                if not tick:
                    break
            return rows

        rows = self.db.execute(
            "SELECT sequence,digest,payload FROM observations WHERE sequence>? ORDER BY sequence LIMIT ?",
            (sequence, limit),
        )
        batch = []
        for number, digest, payload in rows:
            tick = is_tick_payload(payload)
            if batch and not tick:
                break
            batch.append((number, digest, payload, tick))
            if not tick:
                break
        if not batch or batch[0][0] != sequence + 1:
            raise RuntimeError(f"Missing observation {sequence + 1}")
        return batch

    def remember_committed(self, rows, timestamp):
        for number, size, timed, digest, payload, tick in rows:
            self.pending.append((number, size))
            if timed:
                self.journal_commits[number] = timestamp
            self.hot_rows[number] = (digest, payload, tick, size)
            self.hot_bytes += size
        while len(self.hot_rows) > HOT_JOURNAL_ROWS or self.hot_bytes > HOT_JOURNAL_BYTES:
            _, (_, _, _, evicted_size) = self.hot_rows.popitem(last=False)
            self.hot_bytes -= evicted_size
        if rows:
            for ready in self.published.values():
                ready.set()

    def advance(self, profile, sequence):
        self.checkpoints[profile] = sequence
        if min(self.checkpoints.values()) > self.acknowledged and self.ack_timer is None:
            if self.synchronized:
                self.flush_acknowledgements()
            else:
                self.ack_timer = asyncio.get_running_loop().call_later(ACK_DELAY_SECONDS, self.ack_due.set)
        self.changed.set()

    async def persist_acknowledgements(self):
        while True:
            await self.ack_due.wait()
            self.ack_due.clear()
            try:
                self.flush_acknowledgements()
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    self.changed.set()
                    raise
                await asyncio.sleep(0.005)
                self.ack_due.set()

    def flush_acknowledgements(self):
        if self.ack_timer is not None:
            self.ack_timer.cancel()
            self.ack_timer = None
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
        return bool(await self.publish_many([event]))

    async def publish_many(self, events):
        accepted = 0
        offset = 0
        while offset < len(events):
            estimated_size = len(canonical(events[offset]).encode()) + 64
            if estimated_size > MAX_PENDING_BYTES:
                raise ValueError("Observation exceeds the pending journal limit")
            await self.wait_for(lambda: self.sequence - self.acknowledged < self.max_lag
                                and self.pending_bytes + estimated_size <= MAX_PENDING_BYTES)
            rows = []
            recent = {}
            reserved = self.pending_bytes
            sequence, digest = self.sequence, self.digest
            with self.db:
                while offset < len(events):
                    event = events[offset]
                    if (sequence - self.acknowledged >= self.max_lag
                            or reserved + len(canonical(event).encode()) + 64 > MAX_PENDING_BYTES):
                        break
                    offset += 1
                    if event["kind"] == "tick":
                        symbol, stamp = event["symbol"], event["timestamp"]
                        if (not math.isfinite(event["price"]) or event["price"] <= 0
                            or not 0 <= event["observed"] - stamp <= 10_000
                            or ("received_ns" in event and time.time_ns() // 1_000_000 - stamp > 10_000)
                            or stamp <= recent.get(symbol, self.prices.get(symbol, -1))):
                            continue
                        recent[symbol] = stamp
                    timed = "received_ns" in event
                    if timed:
                        event = {**event, "journal_admission_ns": time.time_ns()}
                    payload = canonical(event)
                    sequence += 1
                    digest = hashlib.sha256(((digest or "") + payload).encode()).hexdigest()
                    size = len(payload.encode())
                    self.db.execute("INSERT INTO observations VALUES(?,?,?,0)", (sequence, digest, payload))
                    rows.append((sequence, size, timed, digest, payload, event["kind"] == "tick"))
                    reserved += size
                    if self.synchronized:
                        break
            committed = time.time_ns()
            self.prices.update(recent)
            self.sequence, self.digest = sequence, digest
            self.pending_bytes = reserved
            self.remember_committed(rows, committed)
            accepted += len(rows)
            self.changed.set()
            await asyncio.sleep(0)
            if self.synchronized:
                await self.drain()
        return accepted

    async def drain(self):
        await self.wait_for(lambda: self.acknowledged == self.sequence)

    async def close(self):
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        if self.ack_task is not None:
            self.ack_task.cancel()
            await asyncio.gather(self.ack_task, return_exceptions=True)
        try:
            self.flush_acknowledgements()
        finally:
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
                source = next(root for root in roots.values() if (root / "SOURCE_COMMIT").is_file())
                await stream(feed, source, duration=args.smoke_seconds)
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
