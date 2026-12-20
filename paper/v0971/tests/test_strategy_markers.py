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
    assert markers.record(c,60) is None
    assert markers.record(b,70) is None
    assert markers.record(a,80).startswith("start")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT value FROM trading_meta WHERE key LIKE 'activated_at_ms:%' ORDER BY value").fetchall()==[("10",),("40",),("80",)]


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

def test_snapshot_shows_only_verified_strategy_releases():
    assert markers.snapshot_release("strategy_release:New entry rules") == "New entry rules"
    assert markers.snapshot_release("Strategy · native_execution, native_setups · ccf7b215") == "Exclude stablecoins from setups and entry · 5b064a4"
    assert markers.snapshot_release("Strategy · storage maintenance · abc123") is None
    assert markers.snapshot_release("v0.980-native-setup-preview") is None
    assert markers.snapshot_release("Strategy · paper_risk · 9c608f5f") == "BTC SMA50 entry slot allocation · 5e352db"
    corrected = "C2 · Entry DIR 60–80 inclusive · Setup DIR ≥60 · Ledger corrected · 337b319a"
    assert markers.snapshot_release(corrected) == "C2 · Entry DIR 60–80 inclusive · Setup DIR ≥60 · 337b319a"
