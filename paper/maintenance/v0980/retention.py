"""Local retention for the native M-CORE paper service. All calendar keys are UTC."""
from contextlib import closing
from datetime import date, datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import syslog
import tempfile
import time

DATA = Path("/opt/mcore-v0980-native/data")
MAIN = DATA / "mcore-v0980-native.db"
RETIRED = DATA / "mcore-v0980-native.retired.sqlite3"
ROOT = Path("/var/backups/mcore-v0980-native")
STATE = Path("/var/lib/mcore-v0980-retention")
BACKUPS = ROOT / "snapshots"
DAY = 86400
TRIAL_DIR = re.compile(r"(?:mcore-(?:replay|dir|dir-clean|equity|c2|trial)|c2three|hybrid|ob-retry|ob-rule)\.[a-zA-Z0-9]{6,12}")


def keep_dates(days):
    # A single verified snapshot can serve multiple retention periods.
    keep = set()
    for key, limit in ((lambda d: d, 7), (lambda d: d.isocalendar()[:2], 4),
                       (lambda d: (d.year, d.month), 3)):
        periods = set()
        for day in sorted(days, reverse=True):
            if key(day) not in periods:
                keep.add(day)
                periods.add(key(day))
                if len(periods) == limit:
                    break
    return keep


def copy_database(source, target):
    deadline = time.monotonic() + 90
    wal = Path(str(source) + "-wal")

    def progress(status, left, total):
        if time.monotonic() > deadline or (wal.exists() and wal.stat().st_size > 128 * 1024**2):
            raise TimeoutError("Online backup time or WAL limit reached")

    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db, \
            closing(sqlite3.connect(target)) as copy:
        db.execute("BEGIN")
        db.execute("SELECT rootpage FROM sqlite_schema LIMIT 1").fetchone()
        db.backup(copy, pages=256, progress=progress, sleep=0.05)
        db.rollback()
        copy.execute("PRAGMA journal_mode=DELETE")


def verify(bundle, scratch):
    for source in (MAIN, RETIRED):
        restored = scratch / source.name
        subprocess.run(["zstd", "-qd", bundle / (source.name + ".zst"), "-o", restored], check=True)
        with closing(sqlite3.connect(restored.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError(f"Invalid restored database: {source.name}")
            if source == MAIN:
                for table in ("v093_trades", "v093_trade_events", "v093_equity_snapshots", "candles"):
                    print(table, db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
        restored.unlink()


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def backup(today):
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    if shutil.disk_usage(ROOT).free < 3 * (MAIN.stat().st_size + RETIRED.stat().st_size) + 512 * 1024**2:
        raise RuntimeError("Insufficient space for verified backup")
    final = BACKUPS / today.isoformat()
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        scratch = Path(folder)
        if final.exists():
            verify(final, scratch)
        else:
            bundle = scratch / "bundle"
            bundle.mkdir()
            for source in (MAIN, RETIRED):
                raw = scratch / source.name
                copy_database(source, raw)
                archive = bundle / (source.name + ".zst")
                subprocess.run(["zstd", "-q", "-3", "-T1", raw, "-o", archive], check=True)
                raw.unlink()
                with archive.open("rb") as stream:
                    os.fsync(stream.fileno())
            verify(bundle, scratch)
            sync_directory(bundle)
            bundle.rename(final)
            sync_directory(BACKUPS)
    snapshots = {date.fromisoformat(p.name): p for p in BACKUPS.iterdir()
                 if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name) and p.is_dir() and not p.is_symlink()}
    for day in snapshots.keys() - keep_dates(snapshots):
        folder = snapshots[day]
        names = {MAIN.name + ".zst", RETIRED.name + ".zst"}
        if day < today and {p.name for p in folder.iterdir()} == names:
            for name in names:
                (folder / name).unlink()
            folder.rmdir()


def clean_trials(now, base=Path("/opt")):
    # Only dispensable test copies in dedicated M-CORE workspaces, never before.db or backups.
    for folder in base.iterdir():
        if not TRIAL_DIR.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        if folder.stat().st_uid != 0 or folder.stat().st_mode & 0o022:
            continue
        files = list(folder.rglob("*"))
        if any(f.is_symlink() or f.stat().st_mtime > now - 2 * DAY for f in [folder, *files]):
            continue
        busy = subprocess.run(["lsof", "-nP", "+D", folder], capture_output=True)
        if busy.returncode != 1 or busy.stderr or busy.stdout:
            continue
        for name in ("trial.db", "sample.db", "rehearsal.db", "clone.db"):
            trial = folder / name
            if not trial.is_file() or trial.stat().st_nlink != 1:
                continue
            wal = folder / (name + "-wal")
            shared = folder / (name + "-shm")
            if (wal.exists() and wal.stat().st_size) or set(folder.glob(name + "-*")) - {shared, wal}:
                continue
            with closing(sqlite3.connect(trial.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='v093_trades'").fetchone():
                    continue
            shared.unlink(missing_ok=True)
            wal.unlink(missing_ok=True)
            trial.unlink()
            print("Expired test copy", trial)


def monitor(now):
    disk = shutil.disk_usage("/")
    percent = 100 * disk.used / (disk.used + disk.free)
    warning = next((level for level in (90, 80, 70) if percent >= level), 0)
    path = STATE / "disk.json"
    records = json.loads(path.read_text()) if path.exists() else []
    previous = records[-1]["alert"] if records else 0
    records = [row for row in records if row["at"] > now - 90 * DAY]
    records.append(dict(at=now, free=disk.free, used=disk.used, db=MAIN.stat().st_size, alert=warning))
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(records))
    temporary.replace(path)
    if warning or previous:
        severity = {0: syslog.LOG_NOTICE, 70: syslog.LOG_WARNING, 80: syslog.LOG_ERR, 90: syslog.LOG_CRIT}
        message = f"M-CORE disk {percent:.1f}% used, {disk.free / 1e9:.2f} GB free, threshold {warning}%"
        syslog.syslog(severity[warning], message)
        if warning > previous:
            subprocess.run(["wall", message], check=False)


if __name__ == "__main__":
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "maintenance.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        monitor(time.time())
        if sys.argv[1] == "daily":
            backup(datetime.now(timezone.utc).date())
            clean_trials(time.time())
