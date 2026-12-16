import unittest
from app.strategy.ob_hybrid import Candle, OrderBlock
from app.strategy.v0980 import (
    Setup, Quote, Plan, Position, HOUR, M15, TTL, FEE, score_gate,
    advance_setup, entry_price, net_per_unit, breakeven, admission,
)

class StrategyTests(unittest.TestCase):
    def setup(self):
        return Setup(OrderBlock("test","BTC","LONG",100,98,HOUR,105,70,{}),70)

    def candle(self, t, close=99):
        return Candle(t,99,101,97,close,1)

    def test_gate(self):
        self.assertTrue(score_gate(60,60))
        self.assertFalse(score_gate(59.99,90))
        self.assertFalse(score_gate(90,59.99))
        self.assertFalse(score_gate(None,80))

    def test_retest_no_lookahead(self):
        s=self.setup()
        advance_setup(s,[self.candle(HOUR-M15),self.candle(HOUR)],HOUR)
        self.assertIsNone(s.retest_at)
        advance_setup(s,[self.candle(HOUR)],HOUR+M15)
        self.assertEqual(s.retest_at,HOUR+M15)

    def test_main_quote_and_lab_separate(self):
        s=self.setup()
        t=HOUR+M15
        advance_setup(s,[self.candle(HOUR)],t)
        p=Quote(99,99.5,t+1,t+1)
        q=Quote(100,100.1,t+2,t+2)
        self.assertEqual(entry_price(s,"Main",p,q,t+2),100.1)
        self.assertIsNone(entry_price(s,"Lab",p,q,t+2))
        self.assertIsNone(entry_price(s,"Main",p,q,t+10000))
        self.assertIsNone(entry_price(s,"Main",p,q,HOUR+TTL))

    def test_invalidated(self):
        s=self.setup()
        advance_setup(s,[self.candle(HOUR,97)],HOUR+M15)
        self.assertTrue(s.invalidated)

    def test_fee_adjusted_break_even(self):
        for d in ("LONG","SHORT"):
            self.assertAlmostEqual(net_per_unit(100,breakeven(100,d),d),0)

    def test_partial_and_hard_loss(self):
        p=Position(Plan("LONG",100,98,(104,108,112),50,2.5,5.396),0)
        self.assertAlmostEqual(p.realized,-.2)
        self.assertEqual(p.on_quote(Quote(104,104.1,1,1),1),[("TP1",104)])
        self.assertAlmostEqual(p.remaining,1.25)
        self.assertGreater(p.stop,100)
        self.assertEqual(p.on_quote(Quote(108,108.1,2,2),2),[("TP2",108)])
        self.assertEqual(p.on_quote(Quote(112,112.1,3,3),3),[("TP3",112)])
        self.assertEqual(p.status,"TARGET")
        self.assertEqual(p.remaining,0)
        p=Position(Plan("LONG",100,90,(110,120,130),50,2.5,25),0)
        self.assertEqual(p.on_quote(Quote(94,94.1,1,1),1)[0][0],"HARD_LOSS")
        self.assertLess(p.realized,-12.5)

    def test_capacity(self):
        p=Position(Plan("LONG",100,98,(104,108,112),50,2.5,5.396),0)
        self.assertFalse(admission(1000,{"BTC":p},"BTC"))
        self.assertFalse(admission(1000,{str(i):p for i in range(4)},"BTC"))
        self.assertTrue(admission(1000,{},"BTC"))

if __name__=="__main__":
    unittest.main()
