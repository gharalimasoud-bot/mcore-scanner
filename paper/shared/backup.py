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
                        independent = gate.execute(
                            "SELECT 1 FROM sqlite_schema WHERE name='independent_dispatch'"
                        ).fetchone() and gate.execute("SELECT 1 FROM independent_dispatch").fetchone()
                        usable = tail and (independent or tail[2] == 1)
                        if usable:
                            for db in sources.values():
                                db.execute("BEGIN")
                                db.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone()
                            market = sources[Path("market.sqlite3")]
                            floor = market.execute(
                                "SELECT COALESCE(MAX(sequence),0) FROM observations WHERE acknowledged=1"
                            ).fetchone()[0]
                            for profile, filename in ACCOUNTS.items():
                                relative = Path("accounts") / profile / "data"
                                path = relative / "feed-progress.sqlite3"
                                legacy = sources[path]
                                image = stack.enter_context(closing(sqlite3.connect(":memory:")))
                                if independent:
                                    checkpoint = sources[relative / filename].execute(
                                        "SELECT sequence,digest FROM observation_progress"
                                    ).fetchone()
                                    validate_checkpoint(market, checkpoint, floor)
                                    image.execute("""CREATE TABLE progress (
                                        id INTEGER PRIMARY KEY CHECK(id=1), sequence INTEGER NOT NULL,
                                        digest TEXT NOT NULL)""")
                                    if checkpoint:
                                        image.execute("INSERT INTO progress VALUES(1,?,?)", checkpoint)
                                    image.commit()
                                else:
                                    if legacy.execute("SELECT sequence,digest FROM progress").fetchone() != tail[:2]:
                                        raise RuntimeError(f"Checkpoint mismatch for {path}")
                                    legacy.backup(image)
                                legacy.close()
                                sources[path] = image
                    finally:
                        gate.rollback()
                    if usable:
                        for path, db in sources.items():
                            copy_database(db, staging, path)
                        equity = Path("accounts/main/data/overview-equity.sqlite3")
                        if (root / equity).is_file():
                            # This independent reporting store needs no market writer reservation.
                            with closing(connect(root / equity, False)) as db:
                                copy_database(db, staging, equity)
                            paths[equity] = root / equity
                        return tail[:2], list(paths)
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode & 255 not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                if any(staging.iterdir()):
                    raise
            time.sleep(0.013)
    raise RuntimeError("Could not pin a consistent recovery set")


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


def validate_checkpoint(market, checkpoint, floor):
    if checkpoint is None and floor == 0:
        return
    if checkpoint and checkpoint[0] >= floor and market.execute(
        "SELECT digest FROM observations WHERE sequence=?", (checkpoint[0],)
    ).fetchone() == (checkpoint[1],):
        return
    raise RuntimeError(f"Invalid restored worker checkpoint {checkpoint}")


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
        with closing(connect(Path(temp) / "market.sqlite3", False)) as market:
            if market.execute(TAIL).fetchone()[:2] != tail:
                raise RuntimeError("Restored market checkpoint differs")
            floor = market.execute(
                "SELECT COALESCE(MAX(sequence),0) FROM observations WHERE acknowledged=1"
            ).fetchone()[0]
            for profile, filename in ACCOUNTS.items():
                root = Path(temp) / "accounts" / profile / "data"
                with closing(connect(root / "feed-progress.sqlite3", False)) as mirror:
                    checkpoint = mirror.execute("SELECT sequence,digest FROM progress").fetchone()
                validate_checkpoint(market, checkpoint, floor)
                with closing(connect(root / filename, False)) as account:
                    if account.execute(
                        "SELECT 1 FROM sqlite_schema WHERE name='observation_progress'"
                    ).fetchone() and account.execute(
                        "SELECT sequence,digest FROM observation_progress"
                    ).fetchone() != checkpoint:
                        raise RuntimeError(f"Restored checkpoint differs for {profile}")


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
