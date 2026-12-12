import unittest
from app.strategy.ob_hybrid import (
    Candle, OrderBlock, Swing, Trade, atr, confirmed_pivots,
    confirmation_body_percent, ob_invalidated, register_ob_touch,
    score_ob, TARGET_RR, detect_latest_bos, build_hybrid_ob,
)

class OBHybridCoreTests(unittest.TestCase):
    def test_2_2_pivot_only_after_two_right_candles(self):
        cs = [
            Candle(0, 10, 11, 9, 10),
            Candle(60_000, 10, 12, 9, 11),
            Candle(120_000, 11, 15, 10, 12),
            Candle(180_000, 12, 13, 10, 11),
            Candle(240_000, 11, 12, 9, 10),
            Candle(300_000, 10, 11, 9, 10),
        ]
        pivots = confirmed_pivots(cs, "1m")
        high = [p for p in pivots if p.kind == "HIGH" and p.price == 15]
        self.assertEqual(len(high), 1)
        self.assertEqual(high[0].confirmed_timestamp, 300_000)

    def test_bos_requires_confirmed_external_swing_and_displacement(self):
        cs = []
        for i in range(15):
            cs.append(Candle(i * 3_600_000, 100, 101, 99, 100.2 if i % 2 else 99.8))
        cs.extend([
            Candle(15 * 3_600_000, 100, 106, 99, 102),
            Candle(16 * 3_600_000, 102, 103, 99, 100),
            Candle(17 * 3_600_000, 100, 102, 98, 99),
            Candle(18 * 3_600_000, 99, 101, 98, 100),
            Candle(19 * 3_600_000, 100, 101, 98, 99),
            Candle(20 * 3_600_000, 99, 107, 98.5, 106.5),
        ])
        result = detect_latest_bos(cs, "1h")
        self.assertIsNotNone(result)
        self.assertEqual(result.direction, "LONG")
        self.assertEqual(result.swing.price, 106)
        self.assertTrue(result.ob_candle.bearish)

    def test_hybrid_ob_uses_5m_primary_and_optional_15m_1h_confluence(self):
        def candles(step, zone_high, zone_low):
            result=[]
            for i in range(15):
                result.append(Candle(i*step,100,101,99,100.2 if i%2 else 99.8))
            result.extend([
                Candle(15*step,100,106,99,102),
                Candle(16*step,102,103,99,100),
                Candle(17*step,100,102,98,99),
                Candle(18*step,99,101,98,100),
                Candle(19*step,100,zone_high,zone_low,99),
                Candle(20*step,99,107,106,106.5),
            ])
            return result
        candles_15m = candles(900_000,100.5,98.5)
        candles_15m.append(Candle(21*900_000,100,100.5,99.5,100))
        candles_1h = candles(3_600_000,101,98)
        candles_1h.append(Candle(21*3_600_000,100,100.5,99.5,100))
        ob=build_hybrid_ob("X-SWAP-USDT",candles_5m=candles(300_000,101,98),
                           candles_15m=candles_15m,candles_1h=candles_1h)
        self.assertIsNotNone(ob)
        self.assertEqual((ob.high,ob.low),(101,98))
        self.assertEqual(ob.entry,101)
        self.assertGreaterEqual(ob.score,65)
        self.assertEqual(ob.score_parts["15m_confluence"],10)
        self.assertEqual(ob.score_parts["1h_confluence"],15)

    def test_valid_5m_ob_is_not_rejected_when_15m_and_1h_confluence_are_absent(self):
        candles=[]
        for i in range(15):
            candles.append(Candle(i*300_000,100,101,99,100.2 if i%2 else 99.8))
        candles.extend([
            Candle(15*300_000,100,106,99,102),
            Candle(16*300_000,102,103,99,100),
            Candle(17*300_000,100,102,98,99),
            Candle(18*300_000,99,101,98,100),
            Candle(19*300_000,100,101,98,99),
            Candle(20*300_000,99,107,106,106.5),
        ])
        ob=build_hybrid_ob("X-SWAP-USDT",candles_5m=candles,
                           candles_15m=[],candles_1h=[])
        self.assertIsNotNone(ob)
        self.assertEqual(ob.score_parts["15m_confluence"],0)
        self.assertEqual(ob.score_parts["1h_confluence"],0)

    def test_score_and_optional_confluence(self):
        score, parts = score_ob(sweep=True, fvg=False, h1_confluence=True, m15_confluence=False)
        self.assertEqual(score, 80)
        self.assertEqual(parts["5m_bos"], 20)
        self.assertEqual(parts["15m_confluence"], 0)

    def test_confirmation_requires_direction_and_more_than_half_body(self):
        long_candle = Candle(1, 99, 103, 98, 102)
        self.assertGreater(confirmation_body_percent(long_candle, "LONG", 100), 50)
        self.assertEqual(confirmation_body_percent(Candle(2, 101, 102, 99, 100), "LONG", 100), 0)
        short_candle = Candle(3, 101, 102, 97, 98)
        self.assertGreater(confirmation_body_percent(short_candle, "SHORT", 100), 50)

    def test_ob_invalidation_close_not_wick(self):
        ob = OrderBlock("ob1", "X", "LONG", 105, 100, 0, 110, 80, {})
        self.assertFalse(ob_invalidated(ob, Candle(1, 102, 106, 98, 101)))
        self.assertTrue(ob_invalidated(ob, Candle(2, 101, 103, 97, 99)))

    def test_touch_degrades_and_fourth_invalidates(self):
        ob = OrderBlock("ob1", "X", "LONG", 105, 100, 0, 110, 90, {})
        for expected in (1, 2, 3):
            self.assertTrue(register_ob_touch(ob, Candle(expected, 103, 104, 101, 102)))
        self.assertEqual(ob.quality_score, 50)
        self.assertTrue(register_ob_touch(ob, Candle(4, 103, 104, 101, 102)))
        self.assertTrue(ob.invalidated)

    def test_fixed_10x_margin_and_target_risk_multiples(self):
        trade = Trade("t1", "X", "LONG", 100, 10)
        self.assertEqual(trade.initial_quantity, 1.0)
        trade.set_initial_stop(90, 1, "unit")
        self.assertEqual(trade.targets, [114.0, 118.0, 122.0, 126.0])
        self.assertEqual(TARGET_RR, (1.4, 1.8, 2.2, 2.6))

    def test_delayed_stop_does_not_deactivate_trade(self):
        trade = Trade("t1", "X", "LONG", 100, 10)
        self.assertEqual(trade.status, "ACTIVE")
        self.assertIsNone(trade.stop)
        self.assertEqual(trade.process_candle(Candle(1, 99, 100, 95, 96)), [])
        self.assertEqual(trade.status, "ACTIVE")

    def test_stop_needs_whole_body_beyond_and_exits_at_close(self):
        trade = Trade("t1", "X", "LONG", 100, 10)
        trade.set_initial_stop(90, 1, "unit")
        self.assertEqual(trade.process_candle(Candle(2, 92, 93, 88, 91)), [])
        events = trade.process_candle(Candle(3, 89, 89.5, 87, 88))
        self.assertEqual(events[0]["type"], "STOP_LOSS")
        self.assertEqual(events[0]["price"], 88)
        self.assertEqual(trade.status, "STOPPED OUT")

    def test_one_candle_crossing_all_four_targets_keeps_trade_open_and_halves_each_time(self):
        trade = Trade("t1", "X", "LONG", 100, 10)
        trade.set_initial_stop(90, 1, "unit")
        events = trade.process_candle(Candle(2, 100, 127, 99, 126))
        self.assertEqual([e["type"] for e in events if e["type"].startswith("TP")],
                         ["TP1", "TP2", "TP3", "TP4"])
        self.assertAlmostEqual(trade.remaining_quantity, 0.0625)
        self.assertEqual(trade.status, "ACTIVE")
        self.assertEqual(trade.cycle_pending_since_ms, 60_002)
        self.assertEqual(events[-1]["type"], "CYCLE_COMPLETED")

    def test_next_cycle_uses_swing_stop_and_confirmation_market_price(self):
        trade = Trade("t1", "X", "LONG", 100, 10)
        trade.set_initial_stop(90, 1, "unit")
        trade.process_candle(Candle(2, 100, 127, 99, 126))
        swing = Swing("LOW", 116, 70_000, 190_000, 2.0, False)
        new_targets = trade.start_next_cycle(reference_price=122, new_stop=115.6,
                                             timestamp=190_000, swing=swing)
        self.assertEqual(trade.cycle_number, 2)
        self.assertEqual(trade.cycle_entry_price, 122)
        self.assertEqual(trade.stop, 115.6)
        for actual, expected in zip(new_targets, [130.96, 133.52, 136.08, 138.64], strict=True):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(trade.targets[-4:], new_targets)
        self.assertIsNone(trade.cycle_pending_since_ms)

    def test_next_cycle_rejects_stop_that_would_loosen_protection(self):
        trade = Trade("t1", "X", "LONG", 100, 10)
        trade.set_initial_stop(90, 1, "unit")
        trade.process_candle(Candle(2, 100, 127, 99, 126))
        swing = Swing("LOW", 110, 70_000, 190_000, 2.0, False)
        self.assertIsNone(trade.start_next_cycle(120, 109.6, 190_000, swing))
        self.assertEqual(trade.cycle_number, 1)
        self.assertIsNotNone(trade.cycle_pending_since_ms)

    def test_tp_labels_continue_across_cycles_and_each_closes_half_remaining(self):
        trade = Trade("t1", "X", "LONG", 100, 10)
        trade.set_initial_stop(90, 1, "unit")
        trade.process_candle(Candle(2, 100, 127, 99, 126))
        swing = Swing("LOW", 116, 70_000, 190_000, 2.0, False)
        trade.start_next_cycle(122, 115.6, 190_000, swing)
        events = trade.process_candle(Candle(200_000, 122, 139, 121, 138))
        self.assertEqual([e["type"] for e in events if e["type"].startswith("TP")],
                         ["TP5", "TP6", "TP7", "TP8"])
        self.assertAlmostEqual(trade.remaining_quantity, 0.00390625)
        self.assertEqual(trade.status, "ACTIVE")
        self.assertEqual(trade.cycle_pending_since_ms, 260_000)

    def test_short_cycle_targets_and_swing_stop_are_mirrored(self):
        trade = Trade("t2", "Y", "SHORT", 100, 10)
        trade.set_initial_stop(110, 1, "unit")
        self.assertEqual(trade.targets, [86.0, 82.0, 78.0, 74.0])
        trade.process_candle(Candle(2, 100, 101, 73, 74))
        swing = Swing("HIGH", 84, 70_000, 190_000, 2.0, False)
        targets = trade.start_next_cycle(78, 84.4, 190_000, swing)
        for actual, expected in zip(targets, [69.04, 66.48, 63.92, 61.36]):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(trade.stop, 84.4)

if __name__ == "__main__":
    unittest.main()
