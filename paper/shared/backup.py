"""Publish coordinated SQLite recovery sets for the four paper accounts."""
import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time

from storage import ACCOUNTS, connect


GIB = 1024**3
KEEP_GENERATIONS = 4
GENERATION = re.compile(r"\d{8}T\d{6}Z")
TAIL = "SELECT sequence,digest,acknowledged FROM observations ORDER BY sequence DESC LIMIT 1"


def check_space(destination, required):
    usage = shutil.disk_usage(destination)
    if usage.free - required < max(5 * GIB, usage.total // 5):
        raise RuntimeError("Backup would breach the disk reserve")


def sync(path):
    with open(path, "rb") as stream:
        os.fsync(stream.fileno())


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def copy_databases(root, staging):
    journal = root / "market.sqlite3"
    paths = {Path("market.sqlite3"): journal}
    for profile, filename in ACCOUNTS.items():
        for name in (filename, "feed-progress.sqlite3"):
            relative = Path("accounts") / profile / "data" / name
            paths[relative] = root / relative

    with closing(connect(journal, True)) as gate:
        for _ in range(600):
            try:
                with ExitStack() as stack:
                    sources = {relative: stack.enter_context(closing(connect(path, False)))
                               for relative, path in paths.items()}
                    # Serialize snapshot acquisition with the dispatcher INSERT.
                    # Release the write reservation before copying any database.
                    gate.execute("BEGIN IMMEDIATE")
                    try:
                        tail = gate.execute(TAIL).fetchone()
                        if tail and tail[2] == 1:
                            for db in sources.values():
                                db.execute("BEGIN")
                                db.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone()
                            for path, db in sources.items():
                                if path.name == "feed-progress.sqlite3":
                                    if db.execute("SELECT sequence,digest FROM progress").fetchone() != tail[:2]:
                                        raise RuntimeError(f"Checkpoint mismatch for {path}")
                                    # These tiny databases can use rollback journals.
                                    # Copy and close them before releasing the gate.
                                    image = stack.enter_context(closing(sqlite3.connect(":memory:")))
                                    db.backup(image)
                                    db.close()
                                    sources[path] = image
                    finally:
                        gate.rollback()
                    if tail and tail[2] == 1:
                        for path, db in sources.items():
                            copy_database(db, staging, path)
                        return tail[:2], list(paths)
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode & 255 not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                if any(staging.iterdir()):
                    raise
            time.sleep(0.013)
    raise RuntimeError("Could not pin a common acknowledged checkpoint")


def copy_database(db, staging, relative):
    target = staging / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    size = db.execute("PRAGMA page_size").fetchone()[0]
    check_space(staging, 2 * pages * size)
    started = time.monotonic()

    def guard(status, remaining, total):
        if time.monotonic() - started > 120:
            raise TimeoutError(f"Backup deadline exceeded for {relative}")
        check_space(staging, remaining * size)

    with closing(sqlite3.connect(target)) as backup:
        db.backup(backup, pages=4096, progress=guard, sleep=0.05)
        backup.execute("PRAGMA journal_mode=DELETE").fetchone()
    sync(target)


def verify_restore(staging, files, tail):
    check_space(staging, sum((staging / path).stat().st_size for path in files))
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=staging) as temp:
        for path in files:
            restored = Path(temp) / path
            restored.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(staging / path, restored)
            with closing(connect(restored, False)) as db:
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RuntimeError(f"Restore integrity check failed for {path}")
                if path.name == "market.sqlite3":
                    if db.execute(TAIL).fetchone() != (*tail, 1):
                        raise RuntimeError("Restored market checkpoint differs")
                if path.name == "feed-progress.sqlite3":
                    if db.execute("SELECT sequence,digest FROM progress").fetchone() != tail:
                        raise RuntimeError(f"Restored checkpoint differs for {path}")


def run(root, destination):
    import fcntl

    destination.mkdir(parents=True, exist_ok=True)
    with (destination / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # A terminated prior run can leave an unpublished temporary generation.
        for path in destination.iterdir():
            if re.fullmatch(r"\.pending-[a-z0-9_]{8}", path.name) and not path.is_symlink() and path.is_dir():
                shutil.rmtree(path)
        generation = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=destination) as pending:
            staging = Path(pending) / generation
            staging.mkdir()
            tail, files = copy_databases(root, staging)
            verify_restore(staging, files, tail)
            manifest = staging / "manifest.json"
            manifest.write_text(json.dumps({"sequence": tail[0], "digest": tail[1],
                                            "files": [str(path) for path in files]}, indent=2) + "\n")
            sync(manifest)
            for directory, _, _ in os.walk(staging, topdown=False):
                sync_directory(directory)
            staging.rename(destination / generation)
            sync_directory(destination)
        generations = sorted(path for path in destination.iterdir()
                             if GENERATION.fullmatch(path.name) and not path.is_symlink()
                             and (path / "manifest.json").is_file())
        for expired in generations[:-KEEP_GENERATIONS]:
            shutil.rmtree(expired)
        sync_directory(destination)
        print(f"Restored and verified {generation}: sequence={tail[0]} digest={tail[1]}", flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    run(args.root, args.destination)
