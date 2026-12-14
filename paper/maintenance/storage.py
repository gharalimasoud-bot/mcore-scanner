"""One writer for v0.971's backup rotation and storage maintenance."""
import argparse
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time

DB = Path("/opt/mcore-v0971/data/mcore-v0971.db")
ROOT = Path("/var/backups/mcore-v0971-managed")
STATE = Path("/var/lib/mcore-v0971-storage")
LOCK = Path("/run/lock/mcore-v0971-storage.lock")
MIB = 1024**2
DAY = 86400
LOG = logging.getLogger("mcore-storage")
REQUIRED = {"candles", "v093_trades", "ob_setups", "v093_trade_events",
            "v093_setup_events", "v093_equity_snapshots", "trading_meta"}
TEMP_PREFIXES = ("mcore-browser.", "mcore-lifecycle-stage.", "mcore-recovery-stage.",
                 "mcore-reweight-rehearse.", "mcore-reweight-release.", "mcore-storage-stage.",
                 "mcore-dashboard-check.", "mcore-quote-tests.")


def size(path):
    return path.stat().st_size if path.is_file() else 0


def usage(path="/"):
    disk = shutil.disk_usage(path)
    return 100 * disk.used / (disk.used + disk.free), disk.free


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def sqlite_open(path, mode):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=0)
    return db


def integrity(path, *, legacy=False):
    with closing(sqlite_open(path, "ro")) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError(f"Integrity check failed: {path}")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError(f"Foreign key check failed: {path}")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if not REQUIRED <= tables or (not legacy and "signal_evaluations" in tables):
            raise RuntimeError(f"Unexpected paper database schema: {path}")
        return {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in sorted(REQUIRED - {"candles"})}


def verify(directory, temporary):
    meta = json.loads((directory / "manifest.json").read_text())
    for name, checksum in meta["sha256"].items():
        if name not in ("paper.db.zst", "application.tar") or digest(directory / name) != checksum:
            raise RuntimeError(f"Checksum mismatch: {directory}/{name}")
    unpacked = temporary / "restored.db"
    try:
        with unpacked.open("wb") as target:
            subprocess.run(["zstd", "-dc", directory / "paper.db.zst"], stdout=target, check=True)
        counts = integrity(unpacked, legacy=bool(meta.get("legacy_location")))
        if counts != meta["counts"]:
            raise RuntimeError(f"Restored row counts do not match {directory}")
        return counts
    finally:
        unpacked.unlink(missing_ok=True)


def sync_file(path):
    with path.open("rb") as source:
        os.fsync(source.fileno())


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def managed_backups(kind):
    parent = ROOT / kind
    return sorted((entry for entry in parent.iterdir() if entry.name.startswith("snapshot-")
                   and entry.is_dir() and not entry.is_symlink()
                   and (entry / "manifest.json").is_file()), reverse=True)


def rotate(kind, limit):
    backups = managed_backups(kind)
    if not backups:
        return
    removable = [p for p in backups[limit:] if not (p / "PINNED").exists()
                 and not (p / "PROTECTED").exists()]
    if not removable:
        return
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".verify-") as scratch:
        # Keep the older set intact if the required retained copies cannot be restored.
        for backup in backups[:limit]:
            verify(backup, Path(scratch))
        for backup in removable:
            shutil.rmtree(backup)
            LOG.info("rotated %s", backup)


def create_backup(kind, application=None, pin=False):
    percent, remaining = usage(ROOT)
    if percent >= 90 or remaining < max(512 * MIB, size(DB) * 4):
        raise RuntimeError(f"Backup deferred: free={remaining} utilization={percent:.1f}%")
    parent = ROOT / kind
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".work-") as temporary:
        temporary = Path(temporary)
        bundle = temporary / "bundle"
        bundle.mkdir(mode=0o700)
        raw = temporary / "paper.db"
        deadline = time.monotonic() + 45
        wal = Path(str(DB) + "-wal")
        def progress(status, left, total):
            if time.monotonic() >= deadline or size(wal) >= 128 * MIB:
                raise TimeoutError("Online snapshot exceeded its time or WAL budget")
            if status == sqlite3.SQLITE_OK:
                time.sleep(.003)
        with closing(sqlite_open(DB, "ro")) as source, closing(sqlite3.connect(raw)) as destination:
            # Hold one read snapshot only while copying pages. With an unpinned
            # reader, the market writer can restart every incremental copy.
            source.execute("BEGIN")
            source.execute("SELECT rootpage FROM sqlite_schema LIMIT 1").fetchone()
            source.backup(destination, pages=128, sleep=.05, progress=progress)
            source.rollback()
            destination.execute("PRAGMA journal_mode=DELETE")
        counts = integrity(raw)
        compressed = bundle / "paper.db.zst"
        subprocess.run(["zstd", "-q", "-3", "-T1", "-o", compressed, raw], check=True)
        paths = [compressed]
        if application is not None:
            shutil.copyfile(application, bundle / "application.tar")
            subprocess.run(["tar", "-tf", bundle / "application.tar"], stdout=subprocess.DEVNULL, check=True)
            paths.append(bundle / "application.tar")
        checksums = {path.name: digest(path) for path in paths}
        meta = {"format": 1, "kind": kind, "verified_at": time.time(),
                "sha256": checksums, "counts": counts, "database_bytes": size(raw)}
        (bundle / "manifest.json").write_text(json.dumps(meta, indent=2) + "\n")
        if pin:
            (bundle / "PINNED").touch()
        verify(bundle, temporary)
        for file in bundle.iterdir():
            sync_file(file)
        sync_directory(bundle)
        final = parent / f"snapshot-{time.time_ns():020d}"
        bundle.rename(final)
        sync_directory(parent)
    rotate(kind, 4 if kind == "rotating" else 2)
    LOG.info("verified restorable backup %s counts=%s", final, counts)
    return final


def adopt_rollback(source):
    source = source.resolve(strict=True)
    identity = source.stat()
    if source.parent != ROOT.parent or not source.name.startswith(("mcore-v0971-lifecycle.", "mcore-v0971-recovery.")):
        raise ValueError(f"Unrecognized legacy rollback: {source}")
    parent = ROOT / "rollback"
    final = parent / f"snapshot-{identity.st_mtime_ns:020d}"
    if final.exists():
        return final
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".work-") as scratch:
        temporary = Path(scratch)
        bundle = temporary / "bundle"
        bundle.mkdir(mode=0o700)
        checksums = {}
        for name in ("application.tar", "paper.db.zst"):
            original = source / name
            expected = (source / f"{name}.sha256").read_text().split()[0]
            if original.is_symlink() or digest(original) != expected:
                raise RuntimeError(f"Legacy checksum mismatch: {original}")
            os.link(original, bundle / name)
            checksums[name] = expected
        unpacked = temporary / "restored.db"
        with unpacked.open("wb") as target:
            subprocess.run(["zstd", "-dc", bundle / "paper.db.zst"], stdout=target, check=True)
        counts = integrity(unpacked, legacy=True)
        (bundle / "manifest.json").write_text(json.dumps({
            "format": 1, "kind": "rollback", "verified_at": time.time(),
            "sha256": checksums, "counts": counts, "database_bytes": size(unpacked),
            "legacy_location": str(source),
        }, indent=2) + "\n")
        verify(bundle, temporary)
        sync_file(bundle / "manifest.json")
        sync_directory(bundle)
        bundle.rename(final)
        sync_directory(parent)
    rotate("rollback", 2)
    LOG.info("verified and registered rollback %s from %s", final, source)
    return final



def in_use(path):
    root = str(path)
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            links = [process / item for item in ("cwd", "exe", "root")]
            links.extend((process / "fd").iterdir())
            for link in links:
                try:
                    target = str(link.readlink())
                except FileNotFoundError:
                    continue
                if target in (root, root + " (deleted)") or target.startswith(root + "/"):
                    return True
            maps = process / "maps"
            if maps.is_file():
                for line in maps.read_text(errors="replace").splitlines():
                    mapped = line.split(maxsplit=5)
                    if len(mapped) == 6 and (mapped[5] in (root, root + " (deleted)")
                                             or mapped[5].startswith(root + "/")):
                        return True
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            return True
    return False


def stale_temporary():
    cutoff = time.time() - DAY
    for parent in (Path("/tmp"), Path("/var/tmp"), ROOT):
        for path in parent.iterdir():
            prefixes = (".work-", ".verify-") if parent == ROOT else TEMP_PREFIXES
            if (not path.name.startswith(prefixes) or path.is_symlink() or not path.is_dir()
                    or path.stat().st_mtime >= cutoff or in_use(path)):
                continue
            entries = tuple(path.rglob("*"))
            device = path.stat().st_dev
            if (path.is_mount() or any(item.lstat().st_mtime >= cutoff
                    or item.lstat().st_dev != device or item.is_mount()
                    or item.is_socket() for item in entries)):
                continue
            shutil.rmtree(path)
            LOG.info("removed temporary directory %s", path)


def clean_package_cache():
    cutoff = time.time() - DAY
    for directory, pattern in ((Path("/var/cache/apt/archives"), "*.deb"),
                               (Path("/root/.vscode-server/data/CachedExtensionVSIXs"), "*")):
        for path in directory.glob(pattern):
            if (not path.name.endswith(".lock") and path.name != "lock"
                    and not path.is_symlink() and path.is_file()
                    and path.stat().st_mtime < cutoff and not in_use(path)):
                path.unlink()
                LOG.info("removed package cache %s", path)



def inspect_database():
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".verify-") as temporary:
        directory = next(iter(managed_backups("rotating")), None)
        if directory is None:
            raise RuntimeError("No rotating backup to restore")
        counts = verify(directory, Path(temporary))
    with closing(sqlite_open(DB, "rw")) as db:
        checkpoint = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        pages = db.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        vacuum_mode = db.execute("PRAGMA auto_vacuum").fetchone()[0]
        if vacuum_mode == 2 and pages:
            LOG.info("incremental vacuum available for the next offline maintenance window")
    LOG.info("restored=%s counts=%s WAL busy/log/checkpointed=%s free_bytes=%d vacuum_mode=%d",
             directory.name, counts, checkpoint, pages * page_size, vacuum_mode)
    if pages * page_size >= max(64 * MIB, size(DB) // 5):
        _, remaining = usage(ROOT)
        LOG.warning("full vacuum deferred for offline maintenance; free_bytes=%d required_bytes=%d",
                    remaining, size(DB) * 3)


def allocated_files(path):
    seen = set()
    blocks = 0
    for file in path.rglob("*"):
        try:
            if file.is_symlink() or not file.is_file():
                continue
            stat = file.stat()
        except FileNotFoundError:
            continue
        key = stat.st_dev, stat.st_ino
        if key not in seen:
            blocks += stat.st_blocks
            seen.add(key)
    return blocks * 512


def disk_metrics():
    percent, available = usage(ROOT)
    total_backup = allocated_files(Path("/var/backups"))
    total_logs = allocated_files(Path("/var/log"))
    measurement = {"at": time.time(), "disk_percent": round(percent, 2), "available_bytes": available,
                   "db_bytes": size(DB), "wal_bytes": size(Path(str(DB) + "-wal")),
                   "backup_bytes": total_backup, "log_bytes": total_logs}
    history_path = STATE / "disk.json"
    old = json.loads(history_path.read_text()) if history_path.exists() else []
    recent = [item for item in old if item["at"] > measurement["at"] - 14 * DAY][-335:]
    staged = history_path.with_suffix(".tmp")
    staged.write_text(json.dumps([*recent, measurement]) + "\n")
    staged.replace(history_path)
    if recent and measurement["at"] - recent[0]["at"] >= 3600:
        days = (measurement["at"] - recent[0]["at"]) / DAY
        measurement["db_bytes_per_day"] = round((measurement["db_bytes"] - recent[0]["db_bytes"]) / days)
    severity = "EMERGENCY" if percent >= 90 else "CRITICAL" if percent >= 80 else "PRIORITY" if percent >= 65 else "ROUTINE" if percent >= 50 else "NORMAL"
    (LOG.critical if percent >= 80 else LOG.info)("%s %s", severity, json.dumps(measurement))
    if percent >= 65:
        stale_temporary()
        rotate("rotating", 4)
        rotate("rollback", 2)
    return measurement


@contextmanager
def locked():
    with LOCK.open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("backup", "rollback", "adopt", "daily", "monitor"))
    parser.add_argument("--source", type=Path)
    parser.add_argument("--application", type=Path)
    parser.add_argument("--pin", action="store_true")
    args = parser.parse_args()
    class JournalPriority(logging.Formatter):
        def format(self, record):
            prefix = "<2>" if record.levelno >= logging.CRITICAL else "<4>" if record.levelno >= logging.WARNING else "<6>"
            return prefix + super().format(record)
    handler = logging.StreamHandler()
    handler.setFormatter(JournalPriority("%(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    with locked():
        if args.operation == "backup":
            create_backup("rotating")
        elif args.operation == "rollback":
            if args.application is None:
                parser.error("rollback requires --application with a release archive")
            print(create_backup("rollback", args.application, args.pin))
        elif args.operation == "adopt":
            if args.source is None:
                parser.error("adopt requires --source")
            print(adopt_rollback(args.source))
        elif args.operation == "monitor":
            disk_metrics()
        else:
            stale_temporary()
            clean_package_cache()
            inspect_database()


if __name__ == "__main__":
    main()
