import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from app.core import database
from app.main import v093_overview, v093_equity_history
from app.market.data_engine import DataEngine
from app.signals.evaluation_repository import init_evaluation_table
from app.strategy.ob_hybrid import Candle, Trade, TARGET_RR, confirmation_body_percent
from app.trading import v093_service as strategy
from app.trading.paper_risk import FEE_RATE, slot_allocation


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "paper.db")
    database.init_db()
    init_evaluation_table()
    strategy.init_v093_schema()
    return time.time_ns() // 1_000_000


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
        "v0.971", "v0.971-direction60-ob60",
    ]
    assert overview["setup_score_minimums"] == {"raw_ob": 60, "direction": 60, "combined": 100}


def test_original_candle_entry_thresholds():
    candle = Candle(0, 98, 103, 97, 102, 1)
    assert confirmation_body_percent(candle, "LONG", 100) == 50
    assert strategy.retest_body_fraction("LONG", candle, 100) == 0.5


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
        assert setup["status"] == ("WAITING_5M_CONFIRMATION" if reason is None else "REJECTED_SCORE")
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
        assert strategy._activate_setup(setup, Candle(close, 98, 103, 97, 102, 1)) == (reason is None)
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


@pytest.mark.parametrize("direction,sign", [("LONG", 1), ("SHORT", -1)])
def test_fixed_ladder_and_actual_fill_fees(direction, sign):
    trade = Trade("one", "X", direction, 100, 50, 10)
    trade.set_initial_stop(99 if sign == 1 else 101, 0, "test")
    assert trade.targets == [100 + sign * r for r in TARGET_RR]
    assert list(TARGET_RR) == [2, 4, 8, 12, 16, 20, 25, 40]
    expected_stops = [100, 100, trade.targets[0], trade.targets[0],
                      trade.targets[2], trade.targets[2], trade.targets[4]]
    total_fees = 0
    for i, target in enumerate(trade.targets):
        remaining = trade.remaining_quantity
        candle = Candle(i * 60_000, 100, max(100, target), min(100, target), target, 1)
        events = trade.process_candle(candle)
        assert events[0]["type"] == f"TP{i+1}"
        qty = remaining if i == 7 else remaining / 2
        total_fees += qty * target * FEE_RATE
        assert trade.exit_fees == pytest.approx(total_fees)
        if i < 7:
            assert trade.stop == expected_stops[i]
    assert trade.status == "CLOSED"


def test_stop_exits_at_close_and_wins_same_candle():
    trade = Trade("one", "X", "LONG", 100, 50, 10)
    trade.set_initial_stop(99, 0, "test")
    assert not trade.process_candle(Candle(0, 100, 101, 96, 100, 1))
    events = trade.process_candle(Candle(60_000, 100, 105, 96, 98, 1))
    assert [(event["type"], event["price"]) for event in events] == [("STOP_LOSS", 98)]
    assert trade.realized_pnl == pytest.approx(-10 - 98 * 5 * FEE_RATE)


@pytest.mark.parametrize("five,fifteen,hour,distance,expected", [
    ("BULLISH", "BULLISH", "BULLISH", 4, (8, 2)),
    ("BEARISH", "BEARISH", "BEARISH", -4, (2, 8)),
    ("BULLISH", "BULLISH", "BULLISH", 4.1, (7, 3)),
    ("BULLISH", "BEARISH", "BULLISH", 1, (6, 4)),
    ("BULLISH", "BEARISH", "BEARISH", 1, (5, 5)),
])
def test_dynamic_slot_allocation(five, fifteen, hour, distance, expected):
    intervals = {
        interval: {"status": "VALID", "direction": direction, "distance_percent": distance}
        for interval, direction in zip(("5m", "15m", "1h"), (five, fifteen, hour))
    }
    result = slot_allocation(intervals)
    assert (result["long_slots"], result["short_slots"]) == expected


def test_price_batch_does_not_replace_new_price_with_book_or_older_trade(fresh):
    async def execute():
        engine = DataEngine()
        await engine._on_ws_message({"topic": "wholeRealTime", "data": [{"s": "BTC", "c": 100, "E": 2}]})
        await engine._on_ws_message({"topic": "wholeRealTime", "data": {"s": "BTC", "c": 99, "E": 1}})
        await engine._on_ws_message({"topic": "wholeBookTicker", "data": {"s": "BTC", "b": 99, "a": 101}})
        engine._persist_quotes(engine.pending_prices, engine.pending_books, engine.pending_klines)
        await engine.close()
    asyncio.run(execute())
    with database.get_db() as db:
        assert tuple(db.execute("SELECT last_price,bid,ask,event_time_ms FROM market_tickers").fetchone()) == (100, 99, 101, 2)


def test_persisted_admission_fees_tp1_release_and_reserved_margin(fresh):
    with database.get_db() as db:
        db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,
                   score,score_json,created_at_ms,bos_swing_price,status,direction_score)
                   VALUES('setup','X','LONG',101,98,100,60,'{}',?,105,'WAITING_1M_RETEST',60)""",
                   (fresh - 300_000,))
    candle = Candle(fresh - 60_000, 98, 103, 97, 102, 1)
    with strategy.get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        setup = dict(db.execute("SELECT * FROM ob_setups WHERE ob_id='setup'").fetchone())
        assert strategy._activate_setup(setup, candle)
    row = strategy.list_v093_trades()[0]
    assert row["margin_usd"] == 50
    assert row["entry_fee"] == pytest.approx(0.40)
    assert row["net_realized_pnl"] == pytest.approx(-0.40)
    assert sum(strategy.account_values()) == pytest.approx(999.60)
    with strategy.get_db() as db:
        trade = strategy._load_trade(row["trade_id"])
        trade.set_initial_stop(99, fresh, "test")
        events = trade.process_candle(Candle(fresh, 100, 103, 100, 102, 1))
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
        assert not strategy._activate_setup(dict(setup, symbol="NEW"), candle)
    trade = next(t for t in strategy.list_v093_trades() if t["trade_id"] == row["trade_id"])
    assert trade["capacity_released"] == 1
    assert trade["exit_fees"] == pytest.approx(102 * 2.5 * FEE_RATE)
    assert trade["net_realized_pnl"] == pytest.approx(5 - trade["entry_fee"] - trade["exit_fees"])
    closed = strategy.close_v093_trade(trade["trade_id"], 100, fresh + 120_000)
    assert closed["realized_pnl"] == pytest.approx(5 - (500 + 255 + 250) * FEE_RATE)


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
