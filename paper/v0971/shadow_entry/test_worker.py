import sqlite3,unittest,tempfile
from pathlib import Path
from worker import classify,compare,tick

class TestShadow(unittest.TestCase):
    def test_edges(self):
        for side,c in [('LONG',99),('SHORT',91)]:
            self.assertEqual(classify(side,100,90,c,1,180000)[0],'skip')
            self.assertEqual(classify(side,100,90,c,1,180001)[0],'keep')
        self.assertEqual(classify('LONG',100,90,98.5,1,2)[0],'keep')
        self.assertEqual(classify('SHORT',100,90,91.5,1,2)[0],'keep')
        self.assertEqual(classify('LONG',100,90,None,1,2)[0],'unknown')
    def test_metrics(self):
        a=compare([('P',-1,False,'keep'),('L',-5,False,'skip'),('W',3,True,'skip'),('W',9,False,'unknown')])
        self.assertEqual((a['baseline']['win_pct'],a['shadow']['win_pct'],a['delta'],a['closed_delta']),(50,None,2,5))
    def test_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            src=str(root/'source.db')
            db=sqlite3.connect(src)
            db.executescript("""CREATE TABLE v093_trades(trade_id,symbol,direction,opened_at_ms,status,target_index,realized_pnl,entry_price,remaining_quantity,ob_id);
            CREATE TABLE ob_setups(ob_id,ob_high,ob_low,retest_confirmed_at_ms);
            CREATE TABLE market_tickers(symbol,bid,ask);
            CREATE TABLE candles(symbol,interval,timestamp,close);
            CREATE TABLE v093_trade_events(id,trade_id,details_json);
            INSERT INTO candles VALUES('X','15m',0,99),('X','15m',900000,95);
            INSERT INTO ob_setups VALUES(1,100,90,900000);
            INSERT INTO v093_trades VALUES(1,'X','LONG',905000,'ACTIVE',0,0,100,1,1);
            INSERT INTO market_tickers VALUES('X',101,102);""")
            start=tick('test',src,root)['start']
            db.executescript("""UPDATE candles SET close=95;
            UPDATE v093_trades SET status='CLOSED',realized_pnl=-4;
            INSERT INTO v093_trade_events VALUES(1,1,'{}');""")
            db.close()
            a=tick('test',src,root)
            self.assertEqual(a['start'],start)
            self.assertEqual(a['history']['delta'],4)
