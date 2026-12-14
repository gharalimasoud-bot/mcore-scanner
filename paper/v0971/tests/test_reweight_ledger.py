import json
import sqlite3

import pytest

from app.core import database
from app.signals.scoring import CRITERIA_WEIGHTS, score_evaluation
from app.strategy.ob_hybrid import Swing, score_ob
from app.trading import reweight_ledger as cleanup, v093_service as strategy

OLD_PARTS = dict(zip(cleanup.OLD_OB, (20, 20, 0, 10, 0, 0, 10)))
EVIDENCE = {key: {"status": "PASS", "long_strength": 1, "short_strength": 0}
            for key, weight in CRITERIA_WEIGHTS.items() if weight}


def test_weights_and_applicable_normalization():
    assert list(CRITERIA_WEIGHTS.values()) == [25, 10, 20, 15, 20, 0, 10]
    evidence = dict(EVIDENCE, multi_timeframe={"status": "PASS", "long_strength": 1,
                                             "short_strength": 0, "coverage_fraction": 0.4},
                    rsi_divergence={"status": "MISSING"}, premium_discount={"status": "INVALID"},
                    liquidity={"status": "NEUTRAL", "long_strength": 0, "short_strength": 0})
    result = score_evaluation(evidence)
    assert result["long"]["applicable_max_points"] == 65
    assert result["long"]["score"] == 84.62
    assert "premium_discount" not in result["long"]["breakdown"]
    assert cleanup.rescore_direction(json.dumps(result["long"]["breakdown"]))[0] == 84.62
    ob, breakdown = score_ob(sweep=True, fvg=True, m15_confluence=True, h1_confluence=True)
    assert ob == 100
    assert list(breakdown.values()) == [20, 20, 5, 30, 10, 5, 10]


@pytest.fixture
def paper(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "paper.db")
    database.init_db()
    strategy.init_v093_schema()
    return database.DB_PATH


def setup(db, name="setup", status="WAITING_1M_RETEST"):
    breakdown = score_evaluation(EVIDENCE)["long"]["breakdown"]
    db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,
                   score,score_json,created_at_ms,expires_at_ms,bos_swing_price,status,
                   direction_score,direction_score_json)
                  VALUES(?,?,'LONG',100,99.9,100,60,?,1000,9000000,105,?,100,?)""",
               (name, name, json.dumps(OLD_PARTS), status, json.dumps(breakdown)))


@pytest.mark.parametrize("price,confirmed,entered,expected_status", [
    (99.5, 2000, True, "ACTIVE"),
    (99.5001, 2000, False, "REJECTED_STOP_TOO_TIGHT"),
    (100, 2000, False, "WAITING_1M_RETEST"),
    (0, 2000, False, "WAITING_1M_RETEST"),
    (99, 2001, False, "WAITING_1M_RETEST"),
    (None, 2000, False, "WAITING_1M_RETEST"),
])
def test_stop_known_and_inclusive_at_entry(paper, monkeypatch, price, confirmed, entered, expected_status):
    swings = [] if price is None else [Swing("LOW", price, 1500, confirmed, 1, False)]
    monkeypatch.setattr(strategy, "confirmed_pivots", lambda *args: swings)
    monkeypatch.setattr(strategy, "calculate_initial_stop", lambda *args: price)
    with strategy.get_db() as db:
        setup(db)
        row = dict(db.execute("SELECT * FROM ob_setups").fetchone())
        assert strategy._activate_setup(row, 2000) is entered
        assert db.execute("SELECT status FROM ob_setups").fetchone()[0] == expected_status
        stored = db.execute("SELECT initial_stop, stop_pending_since_ms FROM v093_trades").fetchone()
        assert (tuple(stored) if stored else None) == ((99.5, None) if entered else None)


def test_cleanup_reconciliation_and_rollback(paper, tmp_path, monkeypatch):
    monkeypatch.setattr(strategy, "confirmed_pivots", lambda *args: [Swing("LOW", 99, 1500, 2000, 1, False)])
    with strategy.get_db() as db:
        for name in ("keep", "remove", "pending"):
            setup(db, name)
        for name in ("keep", "remove"):
            assert strategy._activate_setup(dict(db.execute("SELECT * FROM ob_setups WHERE ob_id=?", (name,)).fetchone()), 2000)
        id_keep, id_remove = [db.execute("SELECT trade_id FROM v093_trades WHERE ob_id=?", (name,)).fetchone()[0]
                              for name in ("keep", "remove")]
        trade = strategy._load_trade(id_keep)
        pnl = trade._close_fraction(0.5, 110)
        strategy._save_trade(trade, 3000, [{"type": "TP1", "timestamp": 3000, "price": 110,
                                            "closed_quantity": trade.initial_quantity / 2, "pnl": pnl}])
        db.execute("UPDATE v093_trades SET stop_updates_json='[]' WHERE trade_id=?", (id_remove,))
        db.execute("INSERT INTO candles VALUES('keep','1m',3540000,105,105,105,105,1,1,1)")
        db.execute("INSERT INTO v093_equity_snapshots VALUES(1,3600000,1000,1000,0,0,0)")
        before = dict(db.execute("SELECT * FROM v093_trades WHERE trade_id=?", (id_keep,)).fetchone())
    backup = tmp_path / "rollback.db"
    with sqlite3.connect(paper) as source, sqlite3.connect(backup) as copy:
        source.backup(copy)
        assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    with pytest.raises(RuntimeError, match="force rollback"):
        with database.get_db() as db:
            db.execute("BEGIN IMMEDIATE")
            cleanup.reconcile(db, 3_600_001)
            raise RuntimeError("force rollback")
    with database.get_db() as db:
        assert db.execute("SELECT count(*) FROM v093_trades").fetchone()[0] == 2
        db.execute("BEGIN IMMEDIATE")
        report = cleanup.reconcile(db, 3_600_001)
        assert [x["trade_id"] for x in report["retained"]] == [id_keep]
        assert report["removed"][0]["missing_evidence"]
        assert report["after"]["active_realized_pnl"] == pytest.approx(pnl - 0.4)
        assert report["after"]["fees"] == pytest.approx(0.4 + 110 * 2.5 * 0.0008)
        assert list(db.execute("SELECT trade_id FROM v093_trade_events"))[0][0] == id_keep
        assert db.execute("SELECT count(*) FROM ob_setups WHERE ob_id='remove'").fetchone()[0] == 0
        assert db.execute("SELECT unrealized_pnl_usd FROM v093_equity_snapshots").fetchone()[0] == 12.5
        after = dict(db.execute("SELECT * FROM v093_trades WHERE trade_id=?", (id_keep,)).fetchone())
        assert {k for k in before if before[k] != after[k]} <= {
            "entry_ob_score", "direction_score", "direction_score_json"}
    with sqlite3.connect(backup) as copy, sqlite3.connect(tmp_path / "restored.db") as restored:
        copy.backup(restored)
        assert restored.execute("SELECT count(*) FROM v093_trades").fetchone()[0] == 2
        assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
