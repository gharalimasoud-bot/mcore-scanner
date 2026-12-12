"""Lossless prefix compaction for the live dispatcher or a disposable restore."""
import argparse
from contextlib import ExitStack, closing
import fcntl
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import shutil

from storage import ACCOUNTS, connect


COLUMNS = "sequence,digest,payload,acknowledged"
BATCH = 256
TICK_WARMUP = 10000


def validate(rows, sequence, digest):
    for number, actual, payload, acknowledged in rows:
        digest = hashlib.sha256(((digest or "") + payload).encode()).hexdigest()
        if number != sequence + 1 or actual != digest or acknowledged not in (0, 1):
            raise RuntimeError(f"Invalid market journal chain at sequence {number}")
        sequence = number
    return sequence, digest


def candle_watermarks(payload):
    observation = json.loads(payload)
    if observation["kind"] == "candles":
        for symbol, interval, rows in observation["series"]:
            if rows:
                yield symbol, interval, int(rows[-1][0])


def write_batch(db, boundary):
    anchor = db.execute("SELECT last,digest FROM observation_archive ORDER BY last DESC LIMIT 1").fetchone()
    sequence, digest = anchor or (0, None)
    rows = db.execute(f"""SELECT {COLUMNS} FROM observations
        WHERE sequence<=? ORDER BY sequence LIMIT ?""", (boundary, BATCH)).fetchall()
    if not rows:
        return 0
    last, last_digest = validate(rows, sequence, digest)
    if any(row[3] != 1 for row in rows):
        raise RuntimeError("Cannot compact an unacknowledged observation")
    encoded = json.dumps(rows, separators=(",", ":"), ensure_ascii=False).encode()
    compressed = gzip.compress(encoded, compresslevel=4, mtime=0)
    if gzip.decompress(compressed) != encoded:
        raise RuntimeError("Journal archive verification failed")
    watermarks = {}
    for _, _, payload, _ in rows:
        for symbol, interval, timestamp in candle_watermarks(payload):
            key = symbol, interval
            watermarks[key] = max(timestamp, watermarks.get(key, 0))
    # Compression and payload parsing finish before acquiring the writer lock.
    db.execute("BEGIN IMMEDIATE")
    db.execute("INSERT INTO observation_archive VALUES (?,?,?,?)", (sequence + 1, last, last_digest, compressed))
    db.executemany("""INSERT INTO archived_candle_watermarks VALUES (?,?,?)
        ON CONFLICT(symbol,interval) DO UPDATE SET timestamp=max(timestamp,excluded.timestamp)""",
        ((symbol, interval, timestamp) for (symbol, interval), timestamp in watermarks.items()))
    deleted = db.execute("DELETE FROM observations WHERE sequence BETWEEN ? AND ?", (sequence + 1, last))
    if deleted.rowcount != len(rows):
        raise RuntimeError("Compaction lost its source range")
    return len(rows)


def compact(journal, accounts, maximum_batches, *, online=False):
    with ExitStack() as stack:
        locks = [journal.with_suffix(".archive.lock")]
        if not online:
            locks.insert(0, journal.with_suffix(".lock"))
        for path in locks:
            lock = stack.enter_context(path.open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = stack.enter_context(closing(connect(journal, True)))
        return compact_prefix(db, journal, accounts, maximum_batches, online)


def compact_prefix(db, journal, accounts, maximum_batches, online):
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA busy_timeout=1000")
    tail = db.execute(f"SELECT {COLUMNS} FROM observations WHERE acknowledged=1 ORDER BY sequence DESC LIMIT 1").fetchone()
    if not tail:
        return 0
    boundary = tail[0]
    for profile in ACCOUNTS:
        path = accounts / profile / "data" / "feed-progress.sqlite3"
        with closing(connect(path, False)) as worker:
            worker.execute("PRAGMA busy_timeout=1000")
            checkpoint = worker.execute("SELECT sequence,digest FROM progress").fetchone()
        receipt = db.execute("SELECT digest FROM observations WHERE sequence=?", (checkpoint[0],)).fetchone() if checkpoint else None
        if not checkpoint or receipt != (checkpoint[1],) or (not online and checkpoint != tail[:2]):
            raise RuntimeError(f"Compaction blocked by {profile} checkpoint: {checkpoint}")
        boundary = min(boundary, checkpoint[0])
    warmup = db.execute("""SELECT sequence FROM observations
        WHERE json_extract(payload,'$.kind')='tick' ORDER BY sequence DESC
        LIMIT 1 OFFSET ?""", (TICK_WARMUP - 1,)).fetchone()
    if not warmup:
        return 0
    db.executescript("""
        CREATE TABLE IF NOT EXISTS observation_archive (
            first INTEGER PRIMARY KEY,last INTEGER NOT NULL UNIQUE,
            digest TEXT NOT NULL,compressed BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS archived_candle_watermarks (
            symbol TEXT NOT NULL,interval TEXT NOT NULL,timestamp INTEGER NOT NULL,
            PRIMARY KEY(symbol,interval)
        );
    """)
    total = 0
    for _ in range(maximum_batches):
        if shutil.disk_usage(journal.parent).free < 5 * 1024**3:
            raise RuntimeError("Compaction would breach the disk reserve")
        with db:
            count = write_batch(db, min(warmup[0], boundary) - 1)
        total += count
        if count < BATCH:
            break
    return total


def replay_rows(db):
    sequence, digest = 0, None
    archived = db.execute("SELECT 1 FROM sqlite_schema WHERE name='observation_archive'").fetchone()
    if archived:
        for first, last, expected, compressed in db.execute(
            "SELECT first,last,digest,compressed FROM observation_archive ORDER BY first"
        ):
            rows = json.loads(gzip.decompress(compressed))
            if first != sequence + 1 or not rows or any(row[3] != 1 for row in rows):
                raise RuntimeError(f"Invalid archive range starting at {first}")
            sequence, digest = validate(rows, sequence, digest)
            if (sequence, digest) != (last, expected):
                raise RuntimeError(f"Archive anchor differs at sequence {last}")
            yield from map(tuple, rows)
    for row in db.execute(f"SELECT {COLUMNS} FROM observations ORDER BY sequence"):
        sequence, digest = validate((row,), sequence, digest)
        yield row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", required=True, type=Path)
    parser.add_argument("--accounts", required=True, type=Path)
    parser.add_argument("--batches", type=int, default=16, choices=range(1, 257), metavar="1..256")
    parser.add_argument("--online", action="store_true", help="requires the archive-aware producer on disk")
    args = parser.parse_args()
    print(compact(args.journal, args.accounts, args.batches, online=args.online))
