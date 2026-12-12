import os
import tempfile
import unittest

from app.core import database
from app.strategy.ob_hybrid import Candle
from app.trading.v093_service import (
    init_v093_schema, initialize_live_cursors, list_v093_setups,
    list_v093_trades, list_v093_setups, list_v093_setup_history,
    process_new_5m_candles, process_new_1m_candles,
    process_new_5m_bos, expire_unactivated_setups, process_entry_tick,
    _load_trade, _save_trade, close_v093_trade,
)

class V093FreshDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = database.DB_PATH
        database.DB_PATH = os.path.join(self.tmp.name, "fresh.sqlite3")
        database.init_db()
        init_v093_schema()

    def tearDown(self):
        database.DB_PATH = self.old_path
        self.tmp.cleanup()

    def test_v093_schema_is_idempotent_and_leverage_fixed(self):
        init_v093_schema()
        with database.get_db() as db:
            leverage = db.execute("SELECT value FROM system_state WHERE key='leverage'").fetchone()[0]
            setup_count = db.execute("SELECT COUNT(*) FROM ob_setups").fetchone()[0]
            trade_count = db.execute("SELECT COUNT(*) FROM v093_trades").fetchone()[0]
            legacy_tables = db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('signals','trades','trade_events')").fetchone()[0]
        self.assertEqual(leverage, "10")
        self.assertEqual(setup_count, 0)
        self.assertEqual(trade_count, 0)
        self.assertEqual(legacy_tables, 0)

    def _insert_setup(self, status, confirm_at=None):
        with database.get_db() as db:
            db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,score,score_json,created_at_ms,bos_swing_price,status,five_min_confirmed_at_ms)
                VALUES('ob-test','TEST-SWAP-USDT','LONG',100,95,100,80,'{}',300000,105,?,?)""",
                (status, confirm_at))

    def test_5m_confirmation_timestamp_is_candle_close_not_open(self):
        self._insert_setup("WAITING_5M_CONFIRMATION")
        with database.get_db() as db:
            db.execute("""INSERT INTO candles(symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades)
                VALUES('TEST-SWAP-USDT','5m',300000,99,103,98,100,1,1,1)""")
        self.assertEqual(process_new_5m_candles(["TEST-SWAP-USDT"], 599999), 0)
        confirmed=process_new_5m_candles(["TEST-SWAP-USDT"],600000)
        self.assertEqual(confirmed,1)
        with database.get_db() as db:
            row=db.execute("SELECT status,five_min_confirmed_at_ms FROM ob_setups WHERE ob_id='ob-test'").fetchone()
        self.assertEqual(row["status"],"WAITING_1M_RETEST")
        self.assertEqual(row["five_min_confirmed_at_ms"],600000)

    def test_entry_fills_at_tick_after_closed_1m_breakout_and_stop_can_be_pending(self):
        self._insert_setup("WAITING_1M_RETEST",600000)
        with database.get_db() as db:
            db.execute("INSERT INTO v093_runtime_cursor(symbol,interval,last_timestamp) VALUES('TEST-SWAP-USDT','1m',480000)")
            for ts in (540000,600000):
                db.execute("""INSERT INTO candles(symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades)
                    VALUES('TEST-SWAP-USDT','1m',?,99.75,101,99,100.5,1,1,1)""",(ts,))
        process_new_1m_candles(["TEST-SWAP-USDT"], 660000)
        self.assertEqual(list_v093_trades("ACTIVE"), [])
        self.assertEqual(process_entry_tick("TEST-SWAP-USDT", 99.5, 659999), 0)
        self.assertEqual(process_entry_tick("TEST-SWAP-USDT", 99.5, 660001), 1)
        trades=list_v093_trades("ACTIVE")
        self.assertEqual(len(trades),1)
        self.assertEqual(trades[0]["opened_at_ms"], 660001)
        self.assertEqual(trades[0]["entry_price"], 99.5)
        self.assertIsNone(trades[0]["stop_loss"])
        self.assertEqual(trades[0]["status"],"ACTIVE")

    def test_archived_preentry_tp2_wins_on_a_tick_before_breakout(self):
        from unittest.mock import patch
        from app.trading import v093_service

        self._insert_setup("WAITING_1M_RETEST", 600000)
        with patch.object(v093_service, "_v0965_hypothetical_tp2", return_value=105):
            self.assertEqual(process_entry_tick("TEST-SWAP-USDT", 105, 600001), 0)
        with database.get_db() as db:
            status = db.execute("SELECT status FROM ob_setups WHERE ob_id='ob-test'").fetchone()[0]
            self.assertEqual(status, "CANCELLED_PREENTRY_TP2")
        self.assertEqual(list_v093_trades("ACTIVE"), [])

    def test_trade_cycle_state_survives_database_reload(self):
        with database.get_db() as db:
            db.execute("""INSERT INTO v093_trades(
                trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,
                initial_quantity,remaining_quantity,initial_stop,stop_loss,targets_json,
                target_index,realized_pnl,status,opened_at_ms,cycle_number,cycle_entry_price,
                cycle_pending_since_ms)
                VALUES('cycle-trade','cycle-ob','CYCLE-SWAP-USDT','LONG',100,10,10,
                       1,0.0625,90,112,'[112,114,116,118]',4,1.25,'ACTIVE',1000,1,100,5000)""")
        trade = _load_trade('cycle-trade')
        self.assertEqual(trade.cycle_number, 1)
        self.assertEqual(trade.cycle_entry_price, 100)
        self.assertEqual(trade.cycle_pending_since_ms, 5000)
        trade.cycle_number = 2
        trade.cycle_entry_price = 120
        trade.cycle_pending_since_ms = None
        _save_trade(trade, 6000, [])
        reloaded = _load_trade('cycle-trade')
        self.assertEqual(reloaded.cycle_number, 2)
        self.assertEqual(reloaded.cycle_entry_price, 120)
        self.assertIsNone(reloaded.cycle_pending_since_ms)

    def test_service_starts_next_cycle_only_after_post_tp4_swing_is_confirmed(self):
        with database.get_db() as db:
            db.execute("""INSERT INTO ob_setups(
                ob_id,symbol,direction,ob_high,ob_low,entry,score,score_json,
                created_at_ms,bos_swing_price,status,trade_id)
                VALUES('cycle-ob','CYCLE-SWAP-USDT','LONG',100,95,100,80,'{}',0,105,'ACTIVE','cycle-live')""")
            db.execute("""INSERT INTO v093_trades(
                trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,
                initial_quantity,remaining_quantity,initial_stop,stop_loss,targets_json,
                target_index,realized_pnl,status,opened_at_ms,cycle_number,cycle_entry_price,
                cycle_pending_since_ms)
                VALUES('cycle-live','cycle-ob','CYCLE-SWAP-USDT','LONG',100,10,10,
                       1,0.0625,90,112,'[112,114,116,118]',4,1.0,'ACTIVE',0,1,100,300000)""")
            db.execute("INSERT INTO v093_runtime_cursor(symbol,interval,last_timestamp) VALUES('CYCLE-SWAP-USDT','1m',300000)")
            candles = [
                (240000,116.0,118.0,115.0,116.5),
                (300000,116.5,118.0,114.8,116.0),
                (360000,116.0,117.5,114.5,116.8),
                (420000,116.8,118.0,114.7,117.0),
                (480000,117.0,118.2,114.9,117.2),
            ]
            for ts,o,h,l,c in candles:
                db.execute("""INSERT INTO candles(symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades)
                    VALUES('CYCLE-SWAP-USDT','1m',?,?,?,?,?,1,1,1)""", (ts,o,h,l,c))
        process_new_1m_candles(['CYCLE-SWAP-USDT'], 540000)
        with database.get_db() as db:
            row = db.execute("SELECT cycle_number,cycle_entry_price,cycle_pending_since_ms,stop_loss,targets_json,target_index FROM v093_trades WHERE trade_id='cycle-live'").fetchone()
            events = [r[0] for r in db.execute("SELECT event_type FROM v093_trade_events WHERE trade_id='cycle-live'").fetchall()]
        self.assertEqual(row['cycle_number'], 2)
        self.assertEqual(row['cycle_entry_price'], 117.2)
        self.assertIsNone(row['cycle_pending_since_ms'])
        self.assertGreater(row['stop_loss'], 112)
        self.assertEqual(row['target_index'], 4)
        self.assertEqual(len(__import__('json').loads(row['targets_json'])), 8)
        self.assertIn('CYCLE_SWING_STOP_SET', events)
        self.assertIn('CYCLE_TARGETS_CREATED', events)

    def test_legacy_active_trade_is_migrated_to_new_first_cycle_rr(self):
        with database.get_db() as db:
            db.execute("""INSERT INTO v093_trades(
                trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,
                initial_quantity,remaining_quantity,initial_stop,stop_loss,targets_json,
                target_index,realized_pnl,status,opened_at_ms)
                VALUES('legacy-trade','legacy-ob','LEGACY-SWAP-USDT','LONG',100,10,10,
                       1,0.5,90,100,'[111,112,113,114]',1,1.0,'ACTIVE',1000)""")
        trade = _load_trade('legacy-trade')
        self.assertEqual(trade.cycle_number, 1)
        self.assertEqual(trade.cycle_entry_price, 100)
        for target, rr in zip(trade.targets, (1.4, 1.8, 2.2, 2.6), strict=True):
            self.assertAlmostEqual(target - 100 - 0.0008 * (100 + target), rr * (10 + 0.0008 * 190))

    def test_net_partial_and_final_exit_survive_reload(self):
        for direction, sign in (("LONG", 1), ("SHORT", -1)):
            with self.subTest(direction=direction):
                with database.get_db() as db:
                    db.execute("""INSERT INTO v093_trades(
                        trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,
                        initial_quantity,remaining_quantity,status,opened_at_ms)
                        VALUES(?,?,'TEST-SWAP-USDT',?,100,10,10,1,1,'ACTIVE',1000)""",
                        (direction, direction, direction))
                trade = _load_trade(direction)
                stop = 100 - sign * 0.5
                trade.set_initial_stop(stop, 2000, "test")
                target = trade.targets[0]
                risk = 0.5 + 0.0008 * (100 + stop)
                candle = Candle(60_000, 100, max(100, target), min(100, target), 100, 1)
                events = trade.process_candle(candle)
                self.assertEqual(events[0]["type"], "TP1")
                self.assertAlmostEqual(events[0]["pnl"], 0.5 * 1.4 * risk)
                _save_trade(trade, 120_000, events)
                self.assertEqual(_load_trade(direction).remaining_quantity, 0.5)

                result = close_v093_trade(direction, 100, 180_000)
                expected = 0.5 * sign * (target - 100) - 0.0008 * (100 + 0.5 * target + 0.5 * 100)
                self.assertAlmostEqual(result["realized_pnl"], expected)
                self.assertGreater(expected, 0)
                with database.get_db() as db:
                    event_pnl = db.execute(
                        "SELECT SUM(pnl) FROM v093_trade_events WHERE trade_id=?", (direction,)
                    ).fetchone()[0]
                self.assertAlmostEqual(event_pnl, expected)

    def test_fixed_leverage_is_not_exposed_in_setup_or_trade_api_rows(self):
        with database.get_db() as db:
            db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,score,score_json,created_at_ms,bos_swing_price,status,leverage)
                VALUES('ob1','X-SWAP-USDT','LONG',105,100,105,80,'{}',1,110,'ACTIVE',10)""")
            db.execute("""INSERT INTO v093_trades(trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,initial_quantity,remaining_quantity,status,opened_at_ms)
                VALUES('t1','ob1','X-SWAP-USDT','LONG',105,10,10,0.95238,0.95238,'ACTIVE',1)""")
        setup=list_v093_setups()[0]
        trade=list_v093_trades("ACTIVE")[0]
        self.assertNotIn("leverage", setup)
        self.assertNotIn("leverage", trade)

    def test_initial_5m_cursor_baselines_history_without_strategy_replay(self):
        with database.get_db() as db:
            db.execute("""INSERT INTO candles(symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades)
                VALUES('TEST-SWAP-USDT','5m',0,100,101,99,100,1,100,1)""")
        initialize_live_cursors(["TEST-SWAP-USDT"], 301_000)
        with database.get_db() as db:
            cursor = db.execute("SELECT last_timestamp FROM v093_runtime_cursor WHERE symbol=? AND interval='5m'",
                                ("TEST-SWAP-USDT",)).fetchone()[0]
            signal_count = db.execute("SELECT COUNT(*) FROM ob_setups").fetchone()[0]
        self.assertEqual(cursor, 0)
        self.assertEqual(signal_count, 0)

    def test_symbols_removed_from_watchlist_do_not_accumulate_scanner_backlog(self):
        with database.get_db() as db:
            db.execute("INSERT INTO candles(symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades) VALUES('REMOVED-SWAP-USDT','5m',0,100,101,99,100,1,100,1)")
            db.execute("INSERT INTO v093_runtime_cursor(symbol,interval,last_timestamp) VALUES('REMOVED-SWAP-USDT','5m',0)")
        initialize_live_cursors([], 901_000)
        with database.get_db() as db:
            cursor = db.execute("SELECT last_timestamp FROM v093_runtime_cursor WHERE symbol='REMOVED-SWAP-USDT' AND interval='5m'").fetchone()[0]
        self.assertEqual(cursor,600_000)

    def test_only_supplied_watchlist_symbols_are_eligible_for_new_5m_setups(self):
        from unittest.mock import patch
        from app.strategy.ob_hybrid import OrderBlock
        from app.signals.evaluation_repository import init_evaluation_table

        init_evaluation_table()

        with database.get_db() as db:
            db.execute(
                "INSERT INTO v093_runtime_cursor(symbol,interval,last_timestamp) "
                "VALUES('WATCH-SWAP-USDT','5m',600000)"
            )

            db.execute(
                """INSERT INTO candles(
                    symbol,interval,timestamp,open,high,low,close,
                    volume,quote_volume,trades
                ) VALUES(?, '5m', 900000, 100, 102, 99, 101, 1, 100, 1)""",
                ("WATCH-SWAP-USDT",),
            )

            db.execute(
                """INSERT INTO candles(
                    symbol,interval,timestamp,open,high,low,close,
                    volume,quote_volume,trades
                ) VALUES(?, '15m', 0, 100, 102, 99, 101, 1, 100, 1)""",
                ("WATCH-SWAP-USDT",),
            )

            db.execute(
                """INSERT INTO signal_evaluations(
                    symbol, analyzed_at, source_timestamp, btc_bias, decision,
                    long_score, short_score, coverage_percent, scoring_version,
                    evidence_json, long_breakdown_json, short_breakdown_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "WATCH-SWAP-USDT", 1201000, 0, "NEUTRAL", "LONG",
                    70.0, 40.0, 100.0, "test",
                    "{}", "{}", "{}",
                ),
            )

        ob = OrderBlock(
            "WATCH-SWAP-USDT:LONG:0",
            "WATCH-SWAP-USDT",
            "LONG",
            101, 99, 600000, 105, 70,
            {"5m_bos": 20},
        )

        with patch(
            "app.trading.v093_service.build_hybrid_ob",
            return_value=ob,
        ) as builder:
            created = process_new_5m_bos(
                ["WATCH-SWAP-USDT"],
                1201000,
            )

        self.assertEqual(created, 1)
        builder.assert_called_once()

        with database.get_db() as db:
            rows = db.execute(
                "SELECT symbol,status FROM ob_setups"
            ).fetchall()

        self.assertEqual(
            [(r["symbol"], r["status"]) for r in rows],
            [("WATCH-SWAP-USDT", "WAITING_5M_CONFIRMATION")],
        )


    def test_ob_direction_filter_requires_exact_source_and_independent_thresholds(self):
        from unittest.mock import patch
        from app.strategy.ob_hybrid import OrderBlock
        from app.signals.evaluation_repository import init_evaluation_table
        from app.trading.v093_service import DIRECTION_MINIMUM, MIN_WAITING_OB_SCORE

        init_evaluation_table()
        direction_boundary = DIRECTION_MINIMUM
        ob_boundary = MIN_WAITING_OB_SCORE

        cases = [
            ("LONG-PASS-SWAP-USDT", "LONG", 75.0, direction_boundary, 70.0,
             900000, "WAITING_5M_CONFIRMATION"),
            ("SHORT-PASS-SWAP-USDT", "SHORT", 70.0, 95.0, direction_boundary,
             900000, "WAITING_5M_CONFIRMATION"),
            ("LONG-LOW-SWAP-USDT", "LONG", 69.99, direction_boundary - 0.01, 90.0,
             900000, "REJECTED_LOW_DIRECTION_SCORE"),
            ("SHORT-LOW-SWAP-USDT", "SHORT", 69.99, 90.0, direction_boundary - 0.01,
             900000, "REJECTED_LOW_DIRECTION_SCORE"),
            ("OB-BOUNDARY-SWAP-USDT", "LONG", ob_boundary, direction_boundary, 70.0,
             900000, "REJECTED_LOW_OB_SCORE"),
            ("NO-EVAL-SWAP-USDT", "LONG", 80.0, None, None,
             None, "REJECTED_NO_DIRECTION_EVALUATION"),
            ("STALE-EVAL-SWAP-USDT", "LONG", 80.0, 70.0, 90.0,
             0, "REJECTED_NO_DIRECTION_EVALUATION"),
        ]

        blocks = {}
        symbols = [case[0] for case in cases]

        with database.get_db() as db:
            for index, (symbol, direction, ob_score, long_score,
                        short_score, evaluation_timestamp, expected_status) in enumerate(cases):
                db.execute(
                    "INSERT INTO v093_runtime_cursor(symbol,interval,last_timestamp) "
                    "VALUES(?, '5m', 1500000)",
                    (symbol,),
                )

                db.execute(
                    """INSERT INTO candles(
                        symbol,interval,timestamp,open,high,low,close,
                        volume,quote_volume,trades
                    ) VALUES(?, '5m', 1800000, 100, 102, 99, 101, 1, 100, 1)""",
                    (symbol,),
                )

                # The stale-evaluation case deliberately has only an older 15m candle.
                candle_15m_timestamp = 0 if evaluation_timestamp == 0 else 900000

                db.execute(
                    """INSERT INTO candles(
                        symbol,interval,timestamp,open,high,low,close,
                        volume,quote_volume,trades
                    ) VALUES(?, '15m', ?, 100, 102, 99, 101, 1, 100, 1)""",
                    (symbol, candle_15m_timestamp),
                )

                if evaluation_timestamp is not None:
                    db.execute(
                        """INSERT INTO signal_evaluations(
                            symbol, analyzed_at, source_timestamp, btc_bias, decision,
                            long_score, short_score, coverage_percent, scoring_version,
                            evidence_json, long_breakdown_json, short_breakdown_json
                        ) VALUES(?, ?, ?, 'NEUTRAL', ?, ?, ?, 100, 'test', '{}', '{}', '{}')""",
                        (
                            symbol,
                            2101000 + index,
                            evaluation_timestamp,
                            direction,
                            long_score,
                            short_score,
                        ),
                    )

                blocks[symbol] = OrderBlock(
                    f"{symbol}:OB",
                    symbol,
                    direction,
                    101,
                    99,
                    1500000,
                    105,
                    ob_score,
                    {"5m_bos": 20},
                )

        def fake_build(symbol, **kwargs):
            return blocks[symbol]

        with patch(
            "app.trading.v093_service.build_hybrid_ob",
            side_effect=fake_build,
        ):
            created = process_new_5m_bos(symbols, 2101000)

        self.assertEqual(created, len(cases))

        with database.get_db() as db:
            rows = db.execute(
                "SELECT symbol,status FROM ob_setups"
            ).fetchall()

        actual = {row["symbol"]: row["status"] for row in rows}
        expected = {case[0]: case[6] for case in cases}

        self.assertEqual(actual, expected)


    def test_pending_setup_expires_at_4h_and_is_retained_in_setup_history(self):
        self._insert_setup("WAITING_5M_CONFIRMATION")
        self.assertEqual(expire_unactivated_setups(300_000 + 4*60*60*1000 - 1), 0)
        expired = expire_unactivated_setups(300_000 + 4*60*60*1000)
        self.assertEqual(expired,1)
        self.assertEqual(list_v093_setups(),[])
        history = list_v093_setup_history()
        self.assertEqual(len(history),1)
        self.assertEqual(history[0]["status"],"EXPIRED")
        self.assertEqual(history[0]["events"][-1]["event_type"],"SETUP_EXPIRED")

    def test_active_setup_is_not_expired(self):
        self._insert_setup("ACTIVE")
        self.assertEqual(expire_unactivated_setups(300_000 + 48*60*60*1000),0)
        self.assertEqual(list_v093_setups()[0]["status"],"ACTIVE")

    def test_strategy_upgrade_archives_old_pending_setups_but_preserves_active(self):
        self._insert_setup("WAITING_1M_RETEST", 600000)
        with database.get_db() as db:
            db.execute("""INSERT INTO ob_setups(
                ob_id,symbol,direction,ob_high,ob_low,entry,score,score_json,
                created_at_ms,bos_swing_price,status)
                VALUES('active-old','ACTIVE-SWAP-USDT','LONG',100,95,100,80,'{}',300000,105,'ACTIVE')""")
            db.execute("UPDATE trading_meta SET value='v093-5m-primary-1' WHERE key='strategy_revision'")
        init_v093_schema()
        with database.get_db() as db:
            statuses = dict(db.execute("SELECT ob_id,status FROM ob_setups").fetchall())
        self.assertEqual(statuses["ob-test"],"STRATEGY_REPLACED")
        self.assertEqual(statuses["active-old"],"ACTIVE")
        init_v093_schema()
        with database.get_db() as db:
            self.assertEqual(tuple(db.execute("""SELECT five_min_confirmed_at_ms,breakout_close_ms
                                                 FROM ob_setups WHERE ob_id='ob-test'""").fetchone()), (600000, None))
            self.assertEqual(db.execute("""SELECT count(*) FROM v093_setup_events
                                           WHERE ob_id='ob-test' AND event_type='STRATEGY_REPLACED'""").fetchone()[0], 1)
        history = list_v093_setup_history()
        self.assertTrue(any(x["ob_id"]=="ob-test" and x["status"]=="STRATEGY_REPLACED"
                            for x in history))

if __name__ == "__main__":
    unittest.main()
