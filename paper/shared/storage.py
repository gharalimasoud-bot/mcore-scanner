"""Bound the four v0.97 account candle caches outside the paper feed process."""
import argparse
from contextlib import closing
import logging
from pathlib import Path
import shutil
import sqlite3
import time


ACCOUNTS = {
    "main": "paper-b.sqlite3",
    "lab-a": "paper-b.sqlite3",
    "lab-b": "paper-b.sqlite3",
    "lab-c": "mcore-v0962.db",
}
# Row counts, rather than elapsed time, protect sparse and delisted series.
KEEP = {"1m": 2880, "5m": 1200, "15m": 1200, "1h": 1200, "4h": 400, "1d": 400}
REPLAY_CONTEXT = {"1m": 30, "5m": 1000, "15m": 1000, "1h": 1000,
                  "4h": 200, "1d": 200}
BATCH_SIZE = 256
WAL_CHECK_BYTES = 16 * 1024 * 1024
WAL_MAX_CHECK_BYTES = 64 * 1024 * 1024
CHECK_INTERVAL = 300
LOG = logging.getLogger("mcore.storage")


def connect(path, apply):
    mode = "rw" if apply else "ro"
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=0)


def next_series(db, previous):
    return db.execute(
        """SELECT symbol,interval FROM candles WHERE (symbol,interval) > (?,?)
           ORDER BY symbol,interval LIMIT 1""", previous,
    ).fetchone()


def window_start(db, series, count, through=2**63 - 1):
    row = db.execute(
        """SELECT timestamp FROM candles WHERE symbol=? AND interval=? AND timestamp<=?
           ORDER BY timestamp DESC LIMIT 1 OFFSET ?""", (*series, through, count - 1),
    ).fetchone()
    return row[0] if row else None


def cutoff(db, series):
    symbol, interval = series
    if interval not in KEEP:
        return None
    boundary = window_start(db, series, KEEP[interval])
    if boundary is None:
        return None

    # An open trade or setup can need candles from its original timestamp even
    # after its processing cursor has advanced. Legacy active setups are included.
    pending = db.execute(
        """SELECT MIN(created_at_ms) FROM ob_setups WHERE symbol=?
           AND status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST','ACTIVE')""",
        (symbol,),
    ).fetchone()[0]
    opened = db.execute(
        """SELECT MIN(opened_at_ms) FROM v093_trades WHERE symbol=? AND status='ACTIVE'""",
        (symbol,),
    ).fetchone()[0]
    minute_cursor = "1m" if interval == "1m" else "5m"
    cursor = db.execute(
        """SELECT MIN(last_timestamp) FROM v093_runtime_cursor
           WHERE symbol=? AND interval IN (?,?)""", (symbol, "5m", minute_cursor),
    ).fetchone()[0]
    anchors = [value for value in (pending, opened, cursor) if value is not None]
    if symbol == "BTC-SWAP-USDT" and interval in ("5m", "15m", "1h"):
        # Admission for any symbol can read the BTC SMA at a pending entry's time.
        earliest = db.execute(
            """SELECT MIN(created_at_ms) FROM ob_setups
               WHERE status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')""",
        ).fetchone()[0]
        if earliest is not None:
            anchors.append(earliest)
    if anchors:
        replay_boundary = window_start(db, series, REPLAY_CONTEXT[interval], min(anchors))
        if replay_boundary is None:
            return None
        boundary = min(boundary, replay_boundary)
    return boundary


def prune_step(db, previous, apply=False):
    """Select and optionally remove one batch from one series in one snapshot."""
    with db:
        db.execute("BEGIN")
        series = next_series(db, previous)
        if series is None:
            return ("", ""), 0
        boundary = cutoff(db, series)
        if boundary is None:
            return series, 0
        rows = db.execute(
            """SELECT rowid FROM candles WHERE symbol=? AND interval=? AND timestamp<?
               ORDER BY timestamp LIMIT ?""", (*series, boundary, BATCH_SIZE),
        ).fetchall()
        if apply and rows:
            # If a live writer changed the snapshot, SQLite refuses the upgrade.
            # Foreign key enforcement and the release schema guard prevent side effects.
            ids = ",".join("?" for _ in rows)
            db.execute(f"DELETE FROM candles WHERE rowid IN ({ids})", [row[0] for row in rows])
        return series, len(rows)


def account_schema(db):
    triggers = db.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND tbl_name='candles'").fetchone()
    reference = db.execute(
        """SELECT 1 FROM sqlite_schema s, pragma_foreign_key_list(s.name) f
           WHERE s.type='table' AND f."table"='candles' LIMIT 1""",
    ).fetchone()
    if triggers or reference:
        raise RuntimeError("Candle schema has dependent writes; pruning skipped")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA wal_autocheckpoint=0")


def checkpoint(path):
    wal = Path(f"{path}-wal")
    try:
        size = wal.stat().st_size
    except FileNotFoundError:
        return
    if size < WAL_CHECK_BYTES:
        return
    if size > WAL_MAX_CHECK_BYTES:
        LOG.warning("%s WAL is %s MiB; inspect for a pinned reader", path, size // (1024 * 1024))
        return
    with closing(connect(path, True)) as db:
        busy, frames, copied = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    if busy or copied < frames:
        LOG.warning("%s WAL checkpoint incomplete (%s/%s frames)", path, copied, frames)


def disk_level(used, available):
    # Match Linux df's denominator (exclude blocks reserved for root).
    return 85 if 100 * used >= 85 * (used + available) else (
        75 if 100 * used >= 75 * (used + available) else 0
    )


def monitor_disk(root, previous):
    levels = {}
    for path in (root, Path("/var/log")):
        device = path.stat().st_dev
        if device in levels:
            continue
        usage = shutil.disk_usage(path)
        level = disk_level(usage.used, usage.free)
        levels[device] = level
        if level != previous.get(device, 0):
            if level:
                log = LOG.critical if level == 85 else LOG.warning
                log("Disk threshold %s%% on %s (%s%% used)", level, path,
                    round(100 * usage.used / (usage.used + usage.free), 1))
            else:
                LOG.info("Disk usage below 75%% on %s", path)
    return levels


def run(root, apply):
    account_paths = [root / "accounts" / name / "data" / filename
                     for name, filename in ACCOUNTS.items()]
    journal = root / "market.sqlite3"
    positions = dict.fromkeys(account_paths, ("", ""))
    counts = dict.fromkeys(account_paths, 0)
    for path in account_paths:
        with closing(connect(path, apply)) as db:
            account_schema(db)
            db.execute("SELECT symbol,interval FROM candles LIMIT 1").fetchone()
    LOG.info("Storage maintenance started in %s mode", "prune" if apply else "audit")
    next_check = 0
    levels = {}
    while True:
        for path in account_paths:
            try:
                with closing(connect(path, apply)) as db:
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA wal_autocheckpoint=0")
                    positions[path], count = prune_step(db, positions[path], apply)
                counts[path] += count
            except sqlite3.OperationalError as error:
                if (error.sqlite_errorcode & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
            time.sleep(0.25)

        now = time.monotonic()
        if now >= next_check:
            levels = monitor_disk(root, levels)
            LOG.info("%s rows in bounded batches: %s", "Pruned" if apply else "Eligible",
                     {path.parents[1].name: count for path, count in counts.items()})
            counts = dict.fromkeys(account_paths, 0)
            if apply:
                for path in [*account_paths, journal]:
                    try:
                        checkpoint(path)
                    except (FileNotFoundError, sqlite3.OperationalError) as error:
                        LOG.warning("WAL check skipped for %s: %s", path, error)
            next_check = now + CHECK_INTERVAL


class JournalFormatter(logging.Formatter):
    def format(self, record):
        priority = 2 if record.levelno >= logging.CRITICAL else 4 if record.levelno >= logging.WARNING else 6
        return f"<{priority}>{super().format(record)}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--apply", action="store_true", help="delete obsolete account candles")
    args = parser.parse_args()
    handler = logging.StreamHandler()
    handler.setFormatter(JournalFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    run(args.root, args.apply)
