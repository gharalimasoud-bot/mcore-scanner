import time

import pytest
from fastapi import HTTPException

from app.core import database
from app.strategy.native_mode import NATIVE
from app.signals import evaluation_repository as evaluations
from app.trading import v093_service as strategy
from app.watchlist.service import get_watchlist
from app.web.chart import chart_state


@pytest.fixture
def paper_db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "paper.db")
    monkeypatch.setattr(evaluations, "_cache", evaluations.OrderedDict())
    database.init_db()
    strategy.init_v093_schema()


def test_expiry_boundary_and_trade_evidence(paper_db, monkeypatch):
    boundary = time.time_ns() // 1_000_000
    created = boundary - (12 if NATIVE else 4) * 3_600_000
    with database.get_db() as db:
        db.executemany("""INSERT INTO ob_setups (
            ob_id,symbol,direction,ob_high,ob_low,entry,score,score_json,
            created_at_ms,bos_swing_price,status)
            VALUES (?,'X','LONG',101,98,100,60,'{"fvg":30}',?,105,?)""",
            [(key, created, status) for key, status in (
                ("pending", "WAITING_1M_RETEST"), ("rejected", "REJECTED_SCORE"),
                ("active", "ACTIVE"), ("closed", "STOPPED OUT"),
            )])
        db.executemany("""INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms)
            VALUES (?,'TEST',?)""", [(key, created) for key in ("pending", "rejected", "active", "closed")])
        db.executemany("""INSERT INTO v093_trades (
            trade_id,ob_id,symbol,direction,entry_price,margin_usd,initial_quantity,
            remaining_quantity,status,opened_at_ms)
            VALUES (?,?, 'X','LONG',100,20,1,1,?,?)""",
            [(key, key, status, created) for key, status in (
                ("active", "ACTIVE"), ("closed", "STOPPED OUT"),
            )])
    assert strategy.expire_unactivated_setups(boundary - 1) == 0
    monkeypatch.setattr(time, "time_ns", lambda: (boundary - 1) * 1_000_000)
    assert [s["ob_id"] for s in strategy.list_v093_setups()] == ["pending"]
    monkeypatch.setattr(time, "time_ns", lambda: boundary * 1_000_000)
    assert strategy.list_v093_setups() == strategy.list_v093_setup_history() == []
    with database.get_db() as db, pytest.raises(HTTPException) as error:
        chart_state(db, "setup", "pending")
    assert error.value.status_code == 404
    assert strategy.expire_unactivated_setups(boundary) == 2
    assert strategy.expire_unactivated_setups(boundary) == 0
    with database.get_db() as db:
        for table in ("ob_setups", "v093_setup_events", "v093_trades"):
            assert {row[0] for row in db.execute(f"SELECT ob_id FROM {table}")} == {"active", "closed"}
        assert chart_state(db, "trade", "active")[0]["ob_low"] == 98


def test_restart_recomputes_exact_source_without_future_candles_or_writes(paper_db):
    from app.market.candles import INTERVAL_MS
    from app.signals.market_analyzer import REQUIRED_INTERVALS, analyze_symbol

    now = time.time_ns() // 1_000_000
    interval_name, duration = ("1h", 3_600_000) if NATIVE else ("15m", 900_000)
    source = (now // duration - 2) * duration
    close = source + duration
    with database.get_db() as db:
        for interval in REQUIRED_INTERVALS:
            step = INTERVAL_MS[interval]
            last = (close // step - 1) * step
            for symbol in ("X", "BTC-SWAP-USDT"):
                db.executemany("INSERT INTO candles VALUES(?,?,?,?,?,?,?,?,?,?)", [
                    (symbol, interval, last - i * step, price, price + 2,
                     price - 2, price + 1, 100, 100, 1)
                    for i in range(220) for price in (100 + i % 17,)
                ])
    raw = analyze_symbol("X", close)
    original = evaluations.get_evaluation_for_source("X", source)
    assert original is not None
    assert original["source_timestamp"] == source
    assert original["analyzed_at"] == close
    for direction in ("long", "short"):
        assert original[f"{direction}_score"] == raw[direction]["score"]
        assert original[f"{direction}_breakdown"] == raw[direction]["breakdown"]
    with database.get_db() as db:
        db.executemany("INSERT INTO candles VALUES(?,?,?,?,?,?,?,?,?,?)", [
            ("X", interval_name, source + offset, 500, 600, 400, 510, 100, 100, 1)
            for offset in (duration, 2 * duration)
        ])
    evaluations._cache.clear()  # new process
    assert evaluations.get_evaluation_for_source("X", source) == original
    assert evaluations.get_evaluation_for_source("X", source + 1) is None
    get_watchlist()
    with database.get_db() as db:
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='signal_evaluations'").fetchone()
