from contextlib import closing
from pathlib import Path
import shutil
import sqlite3

import pytest

import storage


@pytest.fixture
def store(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    for kind in ("rotating", "rollback"):
        (root / kind).mkdir(parents=True)
    db_path = tmp_path / "live.db"
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        for table in sorted(storage.REQUIRED):
            db.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO v093_trades VALUES(1)")
        db.commit()
    monkeypatch.setattr(storage, "ROOT", root)
    monkeypatch.setattr(storage, "DB", db_path)
    monkeypatch.setattr(storage, "usage", lambda _: (50, 8 * 1024**3))
    return root


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd is required")
def test_rotates_four_verified_copies_and_preserves_a_pin(store, tmp_path):
    pinned = storage.create_backup("rotating", pin=True)
    for _ in range(5):
        storage.create_backup("rotating")
    backups = storage.managed_backups("rotating")
    assert len(backups) == 5 and pinned in backups
    assert storage.verify(backups[0], tmp_path)["v093_trades"] == 1
    assert not list(store.glob(".work-*"))


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd is required")
def test_corrupt_retained_backup_prevents_rotation(store):
    for _ in range(4):
        storage.create_backup("rotating")
    oldest = storage.managed_backups("rotating")[-1]
    (storage.managed_backups("rotating")[0] / "paper.db.zst").write_bytes(b"corrupt")
    with pytest.raises(RuntimeError, match="Checksum mismatch"):
        storage.create_backup("rotating")
    assert oldest.exists()


def test_emergency_avoids_new_backups(store, monkeypatch):
    monkeypatch.setattr(storage, "usage", lambda _: (91, 8 * 1024**3))
    with pytest.raises(RuntimeError, match="Backup deferred"):
        storage.create_backup("rotating")
    assert storage.managed_backups("rotating") == []


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd is required")
def test_keeps_two_rollback_archives(store, tmp_path):
    import tarfile
    app = tmp_path / "app.tar"
    with tarfile.open(app, "w"):
        pass
    first = storage.create_backup("rollback", app)
    protected = storage.create_backup("rollback", app)
    (protected / "PROTECTED").touch()
    storage.create_backup("rollback", app)
    storage.create_backup("rollback", app)
    assert not first.exists()
    assert len(storage.managed_backups("rollback")) == 3


def test_rejects_reintroduced_evaluation_table(store):
    with sqlite3.connect(storage.DB) as db:
        db.execute("CREATE TABLE signal_evaluations(id INTEGER)")
    with pytest.raises(RuntimeError, match="Unexpected paper database schema"):
        storage.integrity(storage.DB)


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd is required")
def test_online_copy_completes_with_market_writes(store, tmp_path):
    import threading
    import time
    with sqlite3.connect(storage.DB) as db:
        db.execute("INSERT INTO candles VALUES(1)")
        db.execute("CREATE TABLE sample(payload)")
        db.executemany("INSERT INTO sample VALUES(zeroblob(65536))", [()] * 120)
    stop = threading.Event()
    updates = []
    def write_market():
        with sqlite3.connect(storage.DB) as db:
            while not stop.is_set():
                db.execute("UPDATE candles SET id=id+1")
                db.commit()
                updates.append(1)
                time.sleep(.002)
    worker = threading.Thread(target=write_market)
    worker.start()
    try:
        archived = storage.create_backup("rotating")
    finally:
        stop.set()
        worker.join(timeout=3)
    assert len(updates) > 5
    assert storage.verify(archived, tmp_path)["v093_trades"] == 1
