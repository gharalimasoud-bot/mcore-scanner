import sqlite3

from app.core import database
from app.trading import strategy_markers as markers


def test_baseline_changes_restarts_and_rollbacks(tmp_path, monkeypatch):
    path = tmp_path / "paper.db"
    monkeypatch.setattr(database,"DB_PATH",path)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE trading_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        db.execute("INSERT INTO trading_meta VALUES('activated_at_ms:past','10')")
    a = {"engine":"C2","release":"start"}
    b = dict(a,release="New exits")
    c = dict(b,engine="C1")
    assert markers.record(a,20) is None
    assert markers.record(a,30) is None
    first = markers.record(b,40)
    assert first.startswith("New exits")
    assert markers.record(b,50) is None
    assert "engine" in markers.record(c,60)
    assert markers.record(b,70) != first
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT value FROM trading_meta WHERE key LIKE 'activated_at_ms:%' ORDER BY value").fetchall()==[("10",),("40",),("60",),("70",)]


def test_automatic_detection(tmp_path,monkeypatch):
    monkeypatch.setattr(markers,"MODULES",("dynamic",))
    folder=tmp_path/"trading"
    folder.mkdir()
    module=folder/"dynamic.py"
    module.write_text("distance = 2")
    old=markers.signature(tmp_path)
    module.write_text("# comment\ndistance=2")
    assert old==markers.signature(tmp_path)
    module.write_text("distance=3")
    assert old!=markers.signature(tmp_path)
