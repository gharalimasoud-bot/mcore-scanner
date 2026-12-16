import tempfile
import math
import unittest
from pathlib import Path
from app.market.candles import Candle
from app.strategy.ob_hybrid import OrderBlock
from app.strategy.v0980 import Setup,Plan,Position,Quote,HOUR,M15
from app.trading.v0980_store import Store
from app.trading.v0980_runtime import Runtime,suffix,expected,BTC
from app.signals.v0980_scoring import btc_slots,evaluate_hourly
from app.market.candles import INTERVAL_MS

class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.store=Store(Path(self.temp.name)/"paper.db")
        self.markets=[BTC]+[f"X{i}-SWAP-USDT" for i in range(49)]
    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()
    def test_persistence_restart(self):
        ob=OrderBlock("ob",BTC,"LONG",100,98,HOUR,105,70,{})
        s=Setup(ob,70,consumed={"Main"})
        p=Position(Plan("LONG",100,98,(104,108,112),50,2.5,5.396),HOUR)
        with self.store.transaction():
            self.store.save_setup(s)
            self.store.save_trade("trade","Main",BTC,p,None,101)
            self.store.save_events("trade",HOUR,[("ENTRY",100)])
            self.store.save_cursor(BTC,HOUR)
        r=Runtime(self.store,self.markets,.15)
        self.assertIn(BTC,r.active["Main"])
        self.assertNotIn(BTC,r.active["Lab"])
        self.assertAlmostEqual(r.equity("Main"),1000+p.net(101))
        self.assertEqual(r.cursors[BTC],HOUR)
        self.assertEqual(self.store.setups()[0].consumed,{"Main"})
    def test_latest_contiguous_suffix(self):
        stamp=4*M15
        rows=[Candle(t,100,101,99,100,1,100,1) for t in (0,M15,3*M15,4*M15)]
        self.assertEqual([x.timestamp for x in suffix(rows,"15m",stamp)],[3*M15])
        self.assertEqual(expected(stamp,"15m"),3*M15)
    def test_stale_mark_preserved(self):
        p=Position(Plan("LONG",100,98,(104,108,112),50,2.5,5.396),1)
        with self.store.transaction():
            self.store.save_trade("t","Main",BTC,p,None,101)
        r=Runtime(self.store,self.markets,.15)
        r.on_quote(BTC,Quote(90,91,2,2),10000)
        self.assertIn(BTC,r.active["Main"])
        self.assertAlmostEqual(r.marks["t"],101)
        self.assertTrue(r.view()["active"][0]["stale"])
    def test_live_exit_and_restart(self):
        p=Position(Plan("LONG",100,98,(104,108,112),50,2.5,5.396),1)
        with self.store.transaction():
            self.store.save_trade("t","Main",BTC,p,None,100)
        r=Runtime(self.store,self.markets,.15)
        r.on_quote(BTC,Quote(97,97.1,2,2),2)
        self.assertNotIn(BTC,r.active["Main"])
        self.assertEqual(r.closed_stats["Main"]["trades"],1)
        restarted=Runtime(self.store,self.markets,.15)
        self.assertAlmostEqual(restarted.equity("Main"),r.equity("Main"))
        self.assertEqual(restarted.closed_stats["Main"]["trades"],1)
    def test_hourly_score_real_indicators(self):
        rows={}
        end=200*24*HOUR
        for tf in ("15m","1h","4h","1d"):
            d=INTERVAL_MS[tf]
            rows[tf]=[]
            for i in range(120):
                price=100+i*.08+3*math.sin(i/5)
                rows[tf].append(Candle(end-(120-i)*d,price-.1,price+.8,
                    price-.8,price,10,price*10,3))
        scores=evaluate_hourly(rows)
        self.assertEqual(scores["source"],end)
        for side in ("LONG","SHORT"):
            self.assertTrue(0<=scores[side]<=100)

    def test_four_slot_mapping(self):
        self.assertEqual(btc_slots({}),{"LONG":2,"SHORT":2})
        rows={tf:[Candle(i,100+i,101+i,99+i,100+i,1,100,1) for i in range(50)] for tf in ("1h","4h","1d")}
        self.assertEqual(btc_slots(rows),{"LONG":3,"SHORT":1})

if __name__=="__main__":
    unittest.main()
