import time

import pytest

from app.core import database
from app.main import v093_overview
from app.strategy import ob_hybrid
from app.strategy.ob_hybrid import Candle, Swing
from app.trading import recovery, v093_service as strategy

FEE = 0.0008


@pytest.fixture
def paper(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "paper.db")
    database.init_db()
    strategy.init_v093_schema()
    return int(time.time()) * 1_000


def open_position(opened, direction):
    with strategy.get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,
                   score,score_json,created_at_ms,bos_swing_price,status,direction_score)
                   VALUES('setup','X',?,101,99,100,60,'{}',?,105,'WAITING_1M_RETEST',60)""",
                   (direction, opened - 600_000))
        assert strategy._activate_setup(dict(db.execute("SELECT * FROM ob_setups").fetchone()), opened)
    row, = strategy.list_v093_trades()
    assert row["management_mode"] == "PENDING SL"
    assert row["net_realized_pnl"] == pytest.approx(-0.4)
    return row["trade_id"]


def confirm(trade_id, stamp, stop, monkeypatch, book=None):
    candle = Candle(stamp - 60_000, 100, 120, 80, 100, 1)
    monkeypatch.setattr(ob_hybrid, "calculate_initial_stop", lambda *_: stop)
    monkeypatch.setattr(strategy, "confirmed_pivots", lambda *_: [
        Swing("LOW" if stop < 100 else "HIGH", stop, stamp - 180_000, stamp, 1, False)])
    monkeypatch.setattr(time, "time_ns", lambda: stamp * 1_000_000)
    with strategy.get_db() as db:
        trade = strategy._load_trade(trade_id)
        events = strategy._confirm_pending_stop(db, trade, candle, stamp, book)
        strategy._save_trade(trade, stamp, events)
    return strategy.list_v093_trades()[0]


def book_at(price, sign, stamp):
    bid, ask = (price, price + 0.2) if sign == 1 else (price - 0.2, price)
    return bid, ask, stamp, stamp


@pytest.mark.parametrize("distance,mode", [(0.49, "RECOVERY"), (0.50, "NORMAL"), (0.51, "NORMAL")])
@pytest.mark.parametrize("direction,sign", [("LONG", 1), ("SHORT", -1)])
def test_stop_classification_persists_and_preserves_normal_targets(paper, direction, sign, distance, mode, monkeypatch):
    trade_id = open_position(paper, direction)
    row = confirm(trade_id, paper + 60_000, 100 - sign * distance, monkeypatch)
    strategy.init_v093_schema()
    assert strategy.list_v093_trades()[0]["management_mode"] == row["management_mode"] == mode
    assert row["initial_stop"] == pytest.approx(100 - sign * distance)
    assert len(row["targets"]) == (0 if mode == "RECOVERY" else 4)
    if mode == "RECOVERY":
        for key, threshold in (("recovery_target", 0.25), ("recovery_hard_loss", -10)):
            assert recovery.net_liquidation_pnl(100, sign, 5, -0.4, row[key]) == pytest.approx(threshold)


@pytest.mark.parametrize("direction,sign", [("LONG", 1), ("SHORT", -1)])
@pytest.mark.parametrize("threshold,reason", [(0.25, "RECOVERY_TP"), (-10.0, "RECOVERY_HARD_LOSS")])
@pytest.mark.parametrize("at_activation", [False, True])
def test_recovery_exits_use_executable_price_and_account_fees(
    paper, direction, sign, threshold, reason, at_activation, monkeypatch,
):
    trade_id = open_position(paper, direction)
    stamp = paper + 60_000
    boundary = recovery.threshold_price(100, sign, 5, -0.4, threshold)
    gap = 0.10 * sign * (1 if threshold > 0 else -1)
    fill = boundary + gap
    confirm(trade_id, stamp, 100 - sign * 0.4, monkeypatch,
            book_at(fill, sign, stamp) if at_activation else None)
    if not at_activation:
        # A book where only the wrong side crosses the threshold cannot close the trade.
        wrong_side = boundary - gap
        strategy.process_hard_loss_quotes({"X": book_at(wrong_side, sign, stamp + 1)}, now_ms=stamp + 1)
        assert strategy.list_v093_trades()[0]["status"] == "ACTIVE"
    strategy.process_hard_loss_quotes({"X": book_at(fill, sign, stamp + 2)}, now_ms=stamp + 2)
    row, = strategy.list_v093_trades()
    assert sum(e["event_type"] == reason for e in row["events"]) == 1
    assert row["events"][-1]["price"] == fill
    assert row["remaining_quantity"] == 0
    assert row["net_realized_pnl"] == pytest.approx((fill - 100) * sign * 5 - (fill + 100) * 5 * FEE)
    stats = v093_overview()
    assert stats["active_positions"] == stats["active_margin_usd"] == 0
    assert stats["recovery"]["win_rate_percent"] == stats["win_rate_percent"] == (100 if threshold > 0 else 0)
    assert stats["recovery"]["fees_usd"] == pytest.approx((fill + 100) * 5 * FEE)


def test_pending_stop_keeps_25_percent_hard_loss(paper):
    open_position(paper, "LONG")
    strategy.process_hard_loss_quotes({"X": book_at(97, 1, paper + 1)}, now_ms=paper + 1)
    row, = strategy.list_v093_trades()
    assert row["management_mode"] == "PENDING SL"
    assert row["events"][-1]["event_type"] == "HARD_LOSS_25_PERCENT_MARGIN"
