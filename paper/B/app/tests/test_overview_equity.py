from contextlib import closing
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.core import database
from app.main import app
from app.web import equity_history as equity

HOUR = 3_600_000


@pytest.fixture
def account(tmp_path):
    path = tmp_path / "paper-b.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        CREATE TABLE trading_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO trading_meta VALUES('initial_equity','1000');
        CREATE TABLE v093_trades(symbol,direction,entry_price,remaining_quantity,status,realized_pnl);
        INSERT INTO v093_trades VALUES('LONG-SWAP-USDT','LONG',100,2,'ACTIVE',0),
             ('SHORT-SWAP-USDT','SHORT',100,1,'ACTIVE',0),('SETTLED','LONG',100,0,'CLOSED',12);
        CREATE TABLE main_market_prices(symbol TEXT PRIMARY KEY,price,venue_ms);
        INSERT INTO main_market_prices VALUES('LONG-SWAP-USDT',110,3600010),('SHORT-SWAP-USDT',80,3550000);
        CREATE TABLE candles(symbol,interval,timestamp,close);
        INSERT INTO candles VALUES('SHORT-SWAP-USDT','1m',3540000,90),
             ('SHORT-SWAP-USDT','1m',3600000,42),('LONG-SWAP-USDT','1m',3540000,103);
        CREATE TABLE v093_equity_snapshots(timestamp_ms INTEGER UNIQUE,initial_equity_usd,equity_usd,
             realized_pnl_usd,unrealized_pnl_usd,change_percent);
        INSERT INTO v093_equity_snapshots VALUES(100,1000,1001,1,0,.1),(200,1000,1002,2,0,.2);
        CREATE TABLE strategy_activation_history(strategy_revision,previous_revision,activated_at_ms);
        INSERT INTO strategy_activation_history VALUES('recorded-revision','older',125);
        """)
    return path


def test_capture_uses_actual_read_time_and_never_rewrites_history(account):
    store = account.with_name(equity.FILENAME)
    original = account.read_bytes()
    clock = lambda: (HOUR + 100) * 1_000_000
    assert equity.capture(account, store, clock)
    assert not equity.capture(account, store, lambda: (HOUR + 500) * 1_000_000)
    assert equity.capture(account, store, lambda: (3 * HOUR + 7) * 1_000_000)
    with closing(sqlite3.connect(store)) as db:
        first, later = db.execute("SELECT * FROM hourly_snapshots ORDER BY timestamp_ms").fetchall()
    assert first[:4] == pytest.approx((HOUR, HOUR + 100, 1000, 1041.512))
    assert first[4:6] == pytest.approx((12, 29.512))
    assert first[-2:] == (1, 1)
    assert later[:2] == (3 * HOUR, 3 * HOUR + 7)
    assert account.read_bytes() == original


def test_current_and_legacy_hourly_points_and_markers_are_visible(account, monkeypatch):
    store = account.with_name(equity.FILENAME)
    monkeypatch.setattr(database, "DB_PATH", account)
    equity.capture(account, store, lambda: (HOUR + 100) * 1_000_000)
    equity.register(store, "new-revision", HOUR + 250, "verified deployment log", "recorded-revision")
    api = TestClient(app)
    response = api.get("/api/v093/equity-history?hourly=true")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    body = response.json()
    assert [(p["hour_start_ms"], p["timestamp_ms"]) for p in body["snapshots"]] == [
        (0, 200), (HOUR, HOUR + 100)]
    assert [p["timestamp_ms"] for p in api.get("/api/v093/equity-history").json()["snapshots"]] == [
        100, 200, HOUR + 100]
    markers = {r["strategy_revision"]: r["activated_at_ms"] for r in body["activations"]}
    assert markers["recorded-revision"] == 125
    assert markers["new-revision"] == HOUR + 250
    assert markers["v0.97"] == 1797100277000


def test_capture_with_missing_price_leaves_hour_open_for_retry(account):
    with closing(sqlite3.connect(account)) as db, db:
        db.execute("DELETE FROM candles WHERE symbol='SHORT-SWAP-USDT'")
    store = account.with_name(equity.FILENAME)
    with pytest.raises(RuntimeError, match="No recorded price"):
        equity.capture(account, store, lambda: (HOUR + 100) * 1_000_000)
    with closing(sqlite3.connect(store)) as db:
        assert db.execute("SELECT COUNT(*) FROM hourly_snapshots").fetchone() == (0,)
