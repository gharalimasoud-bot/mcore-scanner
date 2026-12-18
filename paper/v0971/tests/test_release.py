import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from app.core import database
from app.strategy.native_mode import NATIVE
from app.main import v093_overview, v093_equity_history
from app.market.data_engine import DataEngine
from app.strategy.ob_hybrid import Candle, Swing, Trade, TARGET_RR, calculate_cycle_stop
from app.trading import cyclic_exits, v093_service as strategy
from app.trading.paper_risk import FEE_RATE, slot_allocation


def legacy_integration(test):
    """Run the original 1m/5m workflow with consistent import-time settings."""
    if not NATIVE:
        return test

    def run_legacy():
        subprocess.run(
            [sys.executable, "-m", "pytest", "-q", f"tests/test_release.py::{test.__name__}"],
            cwd=Path(__file__).resolve().parents[1],
            env=dict(os.environ, MCORE_NATIVE_HOURLY="0", MCORE_NATIVE_ADMISSION="0"),
            check=True, timeout=60,
        )

    return run_legacy


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "paper.db")
    database.init_db()
    strategy.init_v093_schema()
    return time.time_ns() // 1_000_000


def confirm_test_stop(monkeypatch, direction, edge, created, confirmed):
    sign = 1 if direction == "LONG" else -1
    swing = Swing("LOW" if sign == 1 else "HIGH", edge - sign * 2, created + 1, confirmed, 1, False)
    monkeypatch.setattr(strategy, "confirmed_pivots", lambda *args: [swing])


def test_fresh_account_and_hourly_marker(fresh):
    overview = v093_overview()
    assert overview["equity_usd"] == 1000
    assert overview["waiting_setups"] == overview["active_positions"] == overview["closed_trades"] == 0
    hour = fresh // 3_600_000 * 3_600_000
    assert strategy.record_equity_snapshot(hour)
    assert not strategy.record_equity_snapshot(hour + 3_599_999)
    assert strategy.record_equity_snapshot(hour + 3_600_000)
    history = v093_equity_history()
    assert [point["timestamp_ms"] for point in history["snapshots"]] == [hour, hour + 3_600_000]
    assert [row["strategy_revision"] for row in history["activations"]] == [
        ("v0.980" if NATIVE else "v0.971"), strategy.STRATEGY_REVISION,
    ]
    assert overview["setup_score_minimums"] == {"raw_ob": 60, "direction": 60, "combined": 100}


@pytest.mark.parametrize("raw_ob,direction,reason", [
    (60, 60, None),
    (59.99, 100, "OB_SCORE_BELOW_60"),
    (100, 59.99, "DIRECTION_SCORE_BELOW_60"),
    (60, None, "SCORE_MISSING"),
])
def test_score_boundaries_at_admission_and_entry(fresh, monkeypatch, raw_ob, direction, reason):
    close = fresh // 900_000 * 900_000
    bar = Candle(close - 300_000, 98, 103, 97, 102, 1)
    prior_15m = Candle(close - 900_000, 98, 103, 97, 102, 1)
    strategy._save_cursor("X", "5m", bar.timestamp - 300_000)
    with database.get_db() as db:
        db.execute("INSERT INTO candles VALUES('X','5m',?,98,103,97,102,1,1,1)", (bar.timestamp,))
    monkeypatch.setattr(strategy, "_candles", lambda symbol, interval, *args:
                        {"5m": [bar], "15m": [prior_15m]}.get(interval, []))
    monkeypatch.setattr(strategy, "build_hybrid_ob", lambda *args, **kwargs: SimpleNamespace(
        ob_id="setup", symbol="X", direction="LONG", high=101, low=98, entry=100,
        score=raw_ob, score_parts={}, created_at=close, bos_swing_price=105,
    ))
    monkeypatch.setattr(strategy, "get_evaluation_for_source",
                        lambda *args: {"long_score": direction})
    assert strategy.process_new_5m_bos(["X"], close) == int(reason is None)
    with database.get_db() as db:
        setup = dict(db.execute("SELECT * FROM ob_setups").fetchone())
        assert setup["status"] == ("WAITING_1M_RETEST" if reason is None else "REJECTED_SCORE")
        # Model a legacy setup already waiting for the activation check.
        db.execute("UPDATE ob_setups SET status='WAITING_1M_RETEST'")
        db.execute("DELETE FROM trading_meta WHERE key=?", (f"activated_at_ms:{strategy.STRATEGY_REVISION}",))
    original = v093_equity_history()["activations"][0]
    assert strategy.record_equity_snapshot(close)
    snapshots = v093_equity_history()["snapshots"]
    strategy.init_v093_schema()
    history = v093_equity_history()
    assert history["snapshots"] == snapshots
    assert history["activations"][0] == original
    assert history["activations"][1]["strategy_revision"] == strategy.STRATEGY_REVISION
    strategy.init_v093_schema()
    assert v093_equity_history()["activations"] == history["activations"]
    with strategy.get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        setup = dict(db.execute("SELECT * FROM ob_setups").fetchone())
        assert setup["status"] == "WAITING_1M_RETEST"
        setup["touch_count"] = 2
        confirm_test_stop(monkeypatch, "LONG", 100, close, close + 60_000)
        assert strategy._activate_setup(setup, close + 60_000) == (reason is None)
        if reason is None:
            assert db.execute("SELECT entry_ob_score FROM v093_trades").fetchone()[0] == 40
        else:
            assert db.execute("SELECT status FROM ob_setups").fetchone()[0] == "REJECTED_SCORE"
            assert not db.execute("SELECT 1 FROM v093_trades").fetchone()
            for event in db.execute("SELECT details_json FROM v093_setup_events"):
                details = json.loads(event[0])
                assert details["reason"] == reason
                assert details["required_ob_score"] == details["required_direction_score"] == 60
                assert details["required_total_score"] == 100


def no_swing(*_args):
    return None


@pytest.mark.parametrize("direction,sign", [("LONG", 1), ("SHORT", -1)])
@pytest.mark.parametrize("has_swing", [False, True])
def test_three_cycles_and_actual_fill_fees(direction, sign, has_swing):
    trade = Trade("one", "X", direction, 100, 50)
    trade.set_initial_stop(100 - sign, 0, "test")
    assert TARGET_RR == (1.4, 1.8, 2.2, 2.6)
    fees = 0
    stamp = 0
    for cycle in range(1, 4):
        reference, initial_stop = trade.cycle_entry_price, trade.stop
        targets = trade.targets[(cycle - 1) * 4:cycle * 4]
        net_risk = abs(reference - initial_stop) + FEE_RATE * (reference + initial_stop)
        expected = [reference, reference, targets[0] - sign * 0.1 if has_swing else reference,
                    targets[1] - sign * 0.1 if has_swing else targets[0]]
        for index, (target, rr) in enumerate(zip(targets, TARGET_RR)):
            assert sign * (target - reference) - FEE_RATE * (reference + target) == pytest.approx(rr * net_risk)
            stamp += 60_000
            price = target - sign * 0.05 if index == 3 else target
            candle = Candle(stamp, price, max(price, target), min(price, target), price)
            assert not cyclic_exits.close_on_price(trade, target, stamp)
            events = trade.process_candle(candle, lambda _, __, level, ___: level - sign * 0.1 if has_swing else None)
            assert events[0]["cycle"] == cycle and events[0]["cycle_target"] == index + 1
            global_index = (cycle - 1) * 4 + index + 1
            assert events[0]["type"] == f"TP{global_index}"
            quantity = trade.initial_quantity / 2 ** global_index
            assert trade.remaining_quantity == pytest.approx(quantity)
            fees += quantity * target * FEE_RATE
            assert trade.exit_fees == pytest.approx(fees)
            assert trade.stop == pytest.approx(expected[index])
        assert trade.cycle_number == cycle + 1
        assert trade.cycle_entry_price == price
    assert trade.status == "ACTIVE"


@pytest.mark.parametrize("direction,sign,kind", [("LONG", 1, "LOW"), ("SHORT", -1, "HIGH")])
def test_causal_swing_buffer_and_never_loosening(direction, sign, kind):
    trade = Trade("one", "X", direction, 100, 50)
    trade.set_initial_stop(100 - sign, 0, "test")
    trade.stop = 100
    fill, level = 104 if sign > 0 else 96, 102 if sign > 0 else 98
    swings = [Swing(kind, 101 if sign > 0 else 99, 0, 60_000, 1, True),
              Swing(kind, 99 if sign > 0 else 101, 0, 70_000, 1, True),
              Swing(kind, 101.5 if sign > 0 else 98.5, 0, 80_000, 1, True)]
    def select(pivots):
        return cyclic_exits.confirmed_cycle_stop(trade, [], 75_000, level, fill,
                                                 lambda *_: pivots, lambda *_: 1, calculate_cycle_stop)
    assert select(swings) == pytest.approx(100 + sign * .8)
    assert select(swings[1:]) is None


def test_technical_stop_requires_closed_body_and_wins_same_candle():
    trade = Trade("one", "X", "LONG", 100, 50, 10)
    trade.set_initial_stop(99, 0, "test")
    assert not trade.process_candle(Candle(0, 100, 101, 96, 98, 1), no_swing)
    events = trade.process_candle(Candle(60_000, 98.5, 105, 96, 98, 1), no_swing)
    assert [(event["type"], event["price"]) for event in events] == [("STOP_LOSS", 98)]
    assert trade.realized_pnl == pytest.approx(-10 - 98 * 5 * FEE_RATE)


@legacy_integration
def test_pending_cycle_restart_candle_replay_and_live_fallback(fresh):
    stamp = fresh // 60_000 * 60_000
    trade = Trade("one", "X", "LONG", 100, 50)
    trade.set_initial_stop(99, stamp - 60_000, "test")
    tp1, _, _, tp4 = trade.targets
    with strategy.get_db() as db:
        db.execute("""INSERT INTO v093_trades(trade_id,ob_id,symbol,direction,entry_price,
                       margin_usd,initial_quantity,remaining_quantity,status,opened_at_ms)
                       VALUES('one','ob','X','LONG',100,50,5,5,'ACTIVE',?)""", (stamp - 60_000,))
        strategy._save_trade(trade, stamp - 60_000, [])
        strategy._save_cursor("X", "1m", stamp - 60_000)
        db.execute("INSERT INTO candles VALUES('X','1m',?,100,?,99,100,1,1,1)", (stamp, tp4))
    strategy.process_new_1m_candles(["X"], stamp + 60_000)
    strategy.init_v093_schema()
    strategy.process_new_1m_candles(["X"], stamp + 60_000)
    trade = strategy._load_trade("one")
    assert trade.cycle_pending_since_ms == stamp + 60_000
    assert trade.target_index == 4 and len(trade.targets) == 4
    assert trade.stop == tp1
    strategy.process_fallback_quotes({"X": (tp1, stamp + 59_999, stamp + 60_001)})
    assert strategy._load_trade("one").status == "ACTIVE"
    with strategy.get_db() as db:
        db.execute("INSERT INTO candles VALUES('X','1m',?,100,?,99,?,1,1,1)", (stamp + 60_000, tp4, tp4))
    strategy.process_new_1m_candles(["X"], stamp + 120_000)
    trade = strategy._load_trade("one")
    assert trade.cycle_number == 2 and trade.cycle_entry_price == tp4
    assert trade.cycle_pending_since_ms is None and len(trade.targets) == 8
    async def receive_touch_twice():
        engine = DataEngine()
        try:
            frame = {"topic": "wholeRealTime", "data": [{"s": "X", "c": tp1, "E": stamp + 120_000}]}
            await engine._on_ws_message(frame)
            await engine._on_ws_message(frame)
        finally:
            await engine.close()

    asyncio.run(receive_touch_twice())
    with strategy.get_db() as db:
        assert db.execute("SELECT COUNT(*) FROM v093_trade_events WHERE event_type='FALLBACK_STOP_TOUCH'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM v093_trade_events WHERE event_type='CYCLE_TARGETS_CREATED'").fetchone()[0] == 1
        assert db.execute("SELECT capacity_released FROM v093_trades").fetchone()[0] == 1
    assert strategy._load_trade("one").status == "STOPPED OUT"


@pytest.mark.parametrize("five,fifteen,hour,distance,expected", [
    ("BULLISH", "BULLISH", "BULLISH", 4, (8, 2)),
    ("BEARISH", "BEARISH", "BEARISH", -4, (2, 8)),
    ("BULLISH", "BULLISH", "BULLISH", 4.1, (7, 3)),
    ("BULLISH", "BEARISH", "BULLISH", 1, (6, 4)),
    ("BULLISH", "BEARISH", "BEARISH", 1, (5, 5)),
])
def test_dynamic_slot_allocation(five, fifteen, hour, distance, expected, monkeypatch):
    from app.trading import paper_risk

    if NATIVE:
        hourly = {
            tf: {"status": "VALID", "direction": direction, "distance_percent": distance}
            for tf, direction in zip(("1h", "4h", "1d"), (five, fifteen, hour))
        }
        slots = slot_allocation(hourly)
        expected_native = (2, 2)
        if five == fifteen == hour:
            expected_native = (3, 1) if five == "BULLISH" else (1, 3)
        assert (slots["long_slots"], slots["short_slots"]) == expected_native
        assert slots["alignment"] == ("FULL" if five == fifteen == hour else "FALLBACK")

    # Retain all original distance boundaries for the legacy allocator.
    monkeypatch.setattr(paper_risk, "NATIVE", False)
    intervals = {
        interval: {"status": "VALID", "direction": direction, "distance_percent": distance}
        for interval, direction in zip(("5m", "15m", "1h"), (five, fifteen, hour))
    }
    result = slot_allocation(intervals)
    assert (result["long_slots"], result["short_slots"]) == expected


def test_price_batch_does_not_replace_new_price_with_book_or_older_trade(fresh):
    async def execute():
        engine = DataEngine()
        engine.native_quote_symbols = frozenset({"BTC"})
        await engine._on_ws_message({"topic": "wholeRealTime", "data": [{"s": "BTC", "c": 100, "E": 2}]})
        await engine._on_ws_message({"topic": "wholeRealTime", "data": {"s": "BTC", "c": 99, "E": 1}})
        await engine._on_ws_message({"topic": "wholeBookTicker", "data": {"s": "BTC", "b": 99, "a": 101, "E": time.time_ns() // 1_000_000}})
        engine._persist_quotes(engine.pending_prices, engine.pending_books, engine.pending_klines)
        await engine.close()
    asyncio.run(execute())
    with database.get_db() as db:
        assert tuple(db.execute("SELECT last_price,bid,ask,event_time_ms FROM market_tickers").fetchone()) == (100, 99, 101, 2)


@legacy_integration
def test_persisted_admission_fees_tp1_release_and_reserved_margin(fresh, monkeypatch):
    confirm_test_stop(monkeypatch, "LONG", 100, fresh - 300_000, fresh)
    with database.get_db() as db:
        db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,
                   score,score_json,created_at_ms,bos_swing_price,status,direction_score)
                   VALUES('setup','X','LONG',101,98,100,60,'{}',?,105,'WAITING_1M_RETEST',60)""",
                   (fresh - 300_000,))
    with strategy.get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        setup = dict(db.execute("SELECT * FROM ob_setups WHERE ob_id='setup'").fetchone())
        assert strategy._activate_setup(setup, fresh)
    row = strategy.list_v093_trades()[0]
    assert row["margin_usd"] == 50
    assert row["entry_fee"] == pytest.approx(0.40)
    assert row["net_realized_pnl"] == pytest.approx(-0.40)
    assert sum(strategy.account_values()) == pytest.approx(999.60)
    with strategy.get_db() as db:
        trade = strategy._load_trade(row["trade_id"])
        # Normal management begins once the technical swing is confirmed.
        events = strategy._confirm_pending_stop(db, trade, Candle(fresh, 100, 103, 95, 100, 1),
                                                fresh + 60_000, None)
        strategy._save_trade(trade, fresh + 60_000, events)
        tp1 = trade.targets[0]
        events = trade.process_candle(Candle(fresh, 100, tp1, 100, tp1, 1), no_swing)
        strategy._save_trade(trade, fresh + 60_000, events)
        for index in range(9):
            db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,score,
                       score_json,created_at_ms,bos_swing_price,status)
                       VALUES(?,?,'SHORT',102,99,100,50,'{}',?,95,'ACTIVE')""",
                       (f"old{index}", f"symbol{index}", fresh))
            db.execute("""INSERT INTO v093_trades(trade_id,ob_id,symbol,direction,entry_price,
                       margin_usd,leverage,initial_quantity,remaining_quantity,targets_json,status,
                       opened_at_ms,capacity_released)
                       VALUES(?,?,?,'SHORT',100,50,10,5,1,?,'ACTIVE',?,1)""",
                       (f"old{index}", f"old{index}", f"symbol{index}", json.dumps([]), fresh))
        assert not strategy._activate_setup(dict(setup, symbol="NEW"), fresh)
    trade = next(t for t in strategy.list_v093_trades() if t["trade_id"] == row["trade_id"])
    assert trade["capacity_released"] == 1
    assert trade["exit_fees"] == pytest.approx(tp1 * 2.5 * FEE_RATE)
    gross = (tp1 - 100) * 2.5
    assert trade["net_realized_pnl"] == pytest.approx(gross - trade["entry_fee"] - trade["exit_fees"])
    closed = strategy.close_v093_trade(trade["trade_id"], 100, fresh + 120_000)
    assert closed["realized_pnl"] == pytest.approx(gross - (500 + tp1 * 2.5 + 250) * FEE_RATE)


def test_unfilled_setups_can_be_serialized_and_charted(fresh):
    from app.main import v093_setup_history, v093_setups
    from app.web.chart import chart_state

    with database.get_db() as db:
        db.executemany("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,
                       score,score_json,created_at_ms,bos_swing_price,status,direction_score)
                       VALUES(?,'X','LONG',101,98,100,55,'{}',?,105,?,60)""",
                       (("pending", fresh, "WAITING_5M_CONFIRMATION"),
                        ("expired", fresh, "EXPIRED")))
        state, cutoff = chart_state(db, "setup", "pending")
        assert state["active"] and cutoff is None
    pending = v093_setups()["setups"][0]
    assert pending["ob_id"] == "pending" and pending["total_score"] == 115
    page = v093_setup_history(1)
    assert page["total"] == 1 and page["setups"][0]["ob_id"] == "expired"


def test_stream_keeps_latest_quote_and_invalidates_on_disconnect():
    from time import time_ns

    from app.market.live_prices import LivePrices

    async def execute():
        prices = LivePrices()
        now = time_ns() // 1_000_000
        prices.set_connected(True)
        prices.update({"BTC": (100, now, now), "ETH": (5, now, now)})
        frames = prices.frames({"BTC"})
        assert (await anext(frames))["quotes"] == {"BTC": (100, now, now)}
        for quote in range(101, 1001):
            prices.update({"BTC": (quote, now, now)})
        prices.update({"BTC": (99, now - 1, now)})
        assert (await anext(frames))["quotes"] == {"BTC": (1000, now, now)}
        prices.set_connected(False)
        frame = await anext(frames)
        assert not frame["connected"] and frame["quotes"] == {"BTC": None}
        prices.set_connected(True)
        prices.update({"BTC": (2, now - 20_000, now)})
        assert (await anext(frames))["quotes"] == {}
        prices.update({"BTC": (1001, now, now)})
        assert (await anext(frames))["quotes"] == {"BTC": (1001, now, now)}
        await frames.aclose()

    asyncio.run(execute())


def test_incremental_candle_update_reports_receipt_of_new_close(fresh):
    from app.market.candle_cache import update_candle_cache

    stamp = fresh // 60_000 * 60_000
    with database.get_db() as db:
        db.execute(
            "INSERT INTO candles VALUES('X', '1m', ?, 100, 103, 99, 101, 2, 2, 1)",
            (stamp - 60_000,),
        )

    class Exchange:
        async def klines(self, symbol, **kwargs):
            assert symbol == "X"
            return [[stamp, 101, 104, 100, 102, 2, stamp + 59_999, 2, 1],
                    [stamp + 60_000, 102, 105, 101, 103, 2, stamp + 119_999, 2, 1]]

    result = asyncio.run(update_candle_cache("X", "1m", api=Exchange(), server_time=stamp + 60_000))
    assert result["last_timestamp"] == stamp
    assert result["inserted"] == 1
    assert fresh <= result["latest_receipt_ms"] <= time.time_ns() // 1_000_000


@legacy_integration
def test_rollover_prioritizes_existing_setups_only_after_scanner_catches_up(fresh, monkeypatch):
    from app.trading.paper_risk import BTC_SYMBOL, INTERVALS

    duration = 300_000
    boundary = fresh // duration * duration
    previous = boundary - 2 * duration

    async def execute():
        engine = DataEngine()
        engine.contracts = [{"symbol": "X"}]
        engine.ready_5m_bucket = boundary // duration - 1
        calls = []

        async def fetch(symbol, interval, server_time):
            calls.append((symbol, interval))
            interval_ms = {"5m": duration, **INTERVALS}[interval]
            closed_open = server_time // interval_ms * interval_ms - interval_ms
            with database.get_db() as db:
                db.execute("INSERT INTO candles VALUES(?,?,?,100,102,99,101,2,2,1)",
                           (symbol, interval, closed_open))

        async def advance(server_time):
            calls.append(("minute", server_time))

        monkeypatch.setattr(engine, "update_one", fetch)
        monkeypatch.setattr(engine, "advance_minutes", advance)
        monkeypatch.setattr(strategy, "process_new_5m_candles",
                            lambda symbols, stamp: calls.append(("five_minute", stamp)))
        try:
            strategy._save_cursor("X", "5m", previous - duration)
            await engine.prepare_live_rollover(boundary)
            assert calls == []

            strategy._save_cursor("X", "5m", previous)
            with database.get_db() as db:
                db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,
                             score,score_json,created_at_ms,bos_swing_price,status,last_5m_processed_ms)
                             VALUES('waiting','X','LONG',101,98,100,50,'{}',?,105,'WAITING_1M_RETEST',?)""",
                           (previous, previous))
            await engine.prepare_live_rollover(boundary)

            assert set(calls[:-2]) == {(BTC_SYMBOL, interval) for interval in INTERVALS} | {("X", "5m")}
            assert calls[-2:] == [("five_minute", boundary), ("minute", boundary)]
            assert engine.ready_5m_bucket == boundary // duration
        finally:
            await engine.close()

    asyncio.run(execute())


def test_gap_repair_leaves_the_newest_closed_minute_for_live_runner(fresh, monkeypatch):
    from app.market import data_engine

    minute = 60_000
    boundary = fresh // minute * minute
    calls = []

    async def backfill(symbol, interval, start, end, api, server_time):
        calls.append((symbol, interval, start, end, server_time))
        return True

    async def execute():
        engine = DataEngine()
        try:
            with database.get_db() as db:
                db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,
                             score,score_json,created_at_ms,bos_swing_price,status,last_5m_processed_ms)
                             VALUES('waiting','X','LONG',101,98,100,50,'{}',?,105,'WAITING_1M_RETEST',?)""",
                           (boundary, boundary))
            strategy._save_cursor("X", "1m", boundary - 3 * minute)
            monkeypatch.setattr(data_engine, "backfill_candle_range", backfill)
            result = await engine.repair_v093_gaps(boundary)
            assert result["failed_1m_symbols"] == set()
            assert calls == [("X", "1m", boundary - 2 * minute, boundary - minute, boundary)]
        finally:
            await engine.close()

    asyncio.run(execute())


def _waiting_setup(bos, direction):
    edge = 100 if direction == "LONG" else 98
    with database.get_db() as db:
        db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,
                   score,score_json,created_at_ms,expires_at_ms,bos_swing_price,status,
                   five_min_confirmed_at_ms,direction_score,touch_count)
                   VALUES('setup','X',?,100,98,?,60,'{}',?,?,105,'WAITING_1M_RETEST',?,60,0)""",
                   (direction, edge, bos, bos + strategy.SETUP_TTL_MS, bos))
    strategy._save_cursor("X", "1m", bos - 120_000)
    return edge


def _minute(open_time, close):
    with database.get_db() as db:
        db.execute("INSERT INTO candles VALUES('X','1m',?,99,103,95,?,1,1,1)", (open_time, close))
    strategy.process_new_1m_candles(["X"], open_time + 60_000)


def _tick(before, after, previous, current, now=None):
    strategy.process_entry_ticks([("X", (before, previous, previous),
                                  (after, current, current))], now_ms=current if now is None else now)


@pytest.mark.parametrize("direction,sign", [("LONG", 1), ("SHORT", -1)])
def test_live_entry_sequence_exact_edges_and_restart(fresh, direction, sign, monkeypatch):
    bos = fresh // 300_000 * 300_000
    edge = _waiting_setup(bos, direction)
    _minute(bos - 60_000, edge)
    assert strategy.list_v093_setups()[0]["retest_confirmed_at_ms"] is None
    _tick(edge - sign, edge, bos + 1, bos + 2)
    assert not strategy.list_v093_trades()
    _minute(bos, edge)
    armed = bos + 60_000
    assert strategy.list_v093_setups()[0]["retest_confirmed_at_ms"] == armed
    _tick(edge - sign, edge, armed - 2, armed - 1)
    _tick(edge - sign, edge, armed - 1, armed + 1)
    _tick(edge, edge + sign, armed + 1, armed + 2)
    _tick(edge - sign, edge, armed + 1, armed + 2, armed + 32_000)
    assert not strategy.list_v093_trades()
    strategy.init_v093_schema()
    _tick(edge - sign, edge, armed + 3, armed + 4)
    trade, = strategy.list_v093_trades()
    assert trade["management_mode"] == "PENDING SL"
    assert trade["initial_stop"] is None and not trade["targets"]
    strategy.init_v093_schema()
    confirm_test_stop(monkeypatch, direction, edge, bos, armed + 120_000)
    _minute(armed, edge)
    assert strategy.list_v093_trades()[0]["management_mode"] == "PENDING SL"
    _minute(armed + 60_000, edge)
    confirmed, = strategy.list_v093_trades()
    assert confirmed["trade_id"] == trade["trade_id"]
    assert confirmed["management_mode"] == "NORMAL" and len(confirmed["targets"]) == 4
    assert trade["entry_price"] == edge
    assert trade["opened_at_ms"] == armed + 4
    assert trade["margin_usd"] == 50


@pytest.mark.parametrize("direction,bad_close", [("LONG", 97), ("SHORT", 101)])
def test_invalidation_after_inside_close(fresh, direction, bad_close):
    bos = fresh // 300_000 * 300_000
    edge = _waiting_setup(bos, direction)
    _minute(bos - 60_000, edge)
    _minute(bos, 99)
    _minute(bos + 60_000, bad_close)
    sign = 1 if direction == "LONG" else -1
    _tick(edge - sign, edge, bos + 120_001, bos + 120_002)
    assert not strategy.list_v093_trades()
    assert strategy.list_v093_setup_history()[0]["status"] == "INVALIDATED"


@pytest.mark.parametrize("direction,sign", [("LONG", 1), ("SHORT", -1)])
def test_hard_loss_executable_book_with_partials_and_fees(fresh, direction, sign, monkeypatch):
    edge = _waiting_setup(fresh - 120_000, direction)
    confirm_test_stop(monkeypatch, direction, edge, fresh - 120_000, fresh)
    with strategy.get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        setup = dict(db.execute("SELECT * FROM ob_setups").fetchone())
        assert strategy._activate_setup(setup, fresh)
        trade = strategy._load_trade(db.execute("SELECT trade_id FROM v093_trades").fetchone()[0])
        partial_price = edge + sign
        trade._close_fraction(0.5, partial_price)
        strategy._save_trade(trade, fresh + 1, [])
    remaining = trade.remaining_quantity
    limit_price = (sign * edge + (-12.5 - trade.realized_pnl) / remaining) / (sign - FEE_RATE)

    def book(price, t, now=None):
        bid, ask = (price, price + 1) if sign == 1 else (price - 1, price)
        strategy.process_hard_loss_quotes({"X": (bid, ask, t, t)}, now_ms=t if now is None else now)

    book(limit_price - sign, fresh + 2, fresh + 40_000)
    book(limit_price + sign * 0.0001, fresh + 3)
    assert strategy.list_v093_trades()[0]["status"] == "ACTIVE"
    fill = limit_price - sign * 0.0001
    book(fill, fresh + 4)
    strategy.init_v093_schema()
    book(fill, fresh + 4)
    row = strategy.list_v093_trades()[0]
    assert row["status"] == "STOPPED OUT"
    assert row["net_realized_pnl"] == pytest.approx(trade.realized_pnl + remaining * ((fill - edge) * sign - fill * FEE_RATE))
    assert row["net_realized_pnl"] < -12.5
    with database.get_db() as db:
        assert tuple(db.execute("SELECT event_type,price FROM v093_trade_events").fetchone()) == (
            "HARD_LOSS_25_PERCENT_MARGIN", fill)
        assert db.execute("SELECT count(*) FROM v093_trade_events").fetchone()[0] == 1


def test_reset_cutoff_skips_historical_bos_and_advances_cursor(fresh, monkeypatch):
    end = fresh // 300_000 * 300_000
    strategy._save_cursor("X", "5m", end - 600_000)
    with database.get_db() as db:
        db.execute("INSERT INTO trading_meta VALUES('paper_live_since_ms',?)", (str(end),))
        db.execute("INSERT INTO candles VALUES('X','5m',?,98,103,97,102,1,1,1)", (end - 300_000,))
    monkeypatch.setattr(strategy, "build_hybrid_ob", lambda *args, **kwargs: pytest.fail("historical BOS replayed"))
    assert not strategy.process_new_5m_bos(["X"], end)
    assert strategy._runtime_cursor("X", "5m") == end - 300_000


@pytest.mark.parametrize("expire", [False, True])
def test_tick_cannot_activate_fourth_touch_or_expired_setup(fresh, expire):
    bos = fresh // 300_000 * 300_000
    edge = _waiting_setup(bos, "LONG")
    _minute(bos - 60_000, edge)
    _minute(bos, 99)
    current = bos + 300_000
    strategy._save_cursor("X", "1m", current - 60_000)
    with database.get_db() as db:
        cutoff = current + 2 - strategy.SETUP_TTL_MS if expire else bos
        db.execute("""UPDATE ob_setups SET touch_count=3,last_touch_at_ms=?,
                      created_at_ms=?,expires_at_ms=?""",
                   (bos + 60_000, cutoff, cutoff + strategy.SETUP_TTL_MS))
    _tick(edge - 1, edge, current + 1, current + 2)
    assert not strategy.list_v093_trades()
    assert strategy.expire_unactivated_setups(current + 2) == int(expire)
    history = strategy.list_v093_setup_history()
    if expire:
        assert history == []
        with database.get_db() as db:
            assert db.execute("SELECT COUNT(*) FROM v093_setup_events").fetchone()[0] == 0
    else:
        assert history[0]["status"] == "INVALIDATED"


def test_stream_sends_latest_per_symbol_after_consumer_stalls():
    import asyncio
    import time
    from app.market.live_prices import LivePrices

    async def verify():
        prices = LivePrices()
        prices.set_connected(True)
        now = time.time_ns() // 1_000_000
        prices.update({"BTC": (100, now, now), "ETH": (50, now, now)})
        stream = prices.frames({"BTC", "ETH"})
        first = await asyncio.wait_for(anext(stream), 1)
        assert set(first["quotes"]) == {"BTC", "ETH"}

        # The generator remains paused at its yield while prices keep arriving.
        prices.update({"BTC": (101, now + 1, now + 1), "OTHER": (20, now, now)})
        prices.update({"BTC": (99, now - 1, now + 2), "ETH": (51, now + 2, now + 2)})
        prices.update({"BTC": (102, now + 3, now + 3)})
        latest = await asyncio.wait_for(anext(stream), 1)
        assert latest["quotes"] == {"BTC": (102, now + 3, now + 3), "ETH": (51, now + 2, now + 2)}
        await stream.aclose()

        # A fresh subscription must not advertise an expired quote as live.
        prices.update({"OLD": (1, now - 15_000, now)})
        stream = prices.frames({"OLD"})
        assert (await asyncio.wait_for(anext(stream), 1))["quotes"] == {}
        await stream.aclose()

    asyncio.run(verify())
