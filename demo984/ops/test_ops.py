import sqlite3,datetime,unittest
from maintain import keep_dates
from quotes import apply
from observe import delta,aggregate

UPSERT="""INSERT INTO market_tickers(symbol,bid,ask,event_time_ms,updated_at_ms)
VALUES(?,?,?,0,?) ON CONFLICT(symbol) DO UPDATE SET bid=excluded.bid,ask=excluded.ask,
updated_at_ms=excluded.updated_at_ms"""

class Tests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
        create table market_tickers(symbol text primary key,bid,ask,event_time_ms,updated_at_ms,price_received_at_ms,last_price);
        create table demo_attempts(id); create table demo_funding(id);
        create table v093_trades(status,symbol);create table ob_setups(status,symbol);
        create index idx_v093_trades_status_symbol on v093_trades(status,symbol);
        create index idx_ob_setups_status_symbol on ob_setups(status,symbol);
        insert into v093_trades values('ACTIVE','held');
        insert into ob_setups values('WAITING_1M_RETEST','armed'),('WAITING_5M_CONFIRMATION','watch');
        """)
        apply(self.db,True)
    def test_idle_only(self):
        db=self.db
        for symbol in ['idle','BTC-SWAP-USDT','held','armed','watch']:
            db.executemany(UPSERT,[(symbol,1,2,1000),(symbol,1,2,1010)])
            self.assertEqual(db.execute('select updated_at_ms from market_tickers where symbol=?',(symbol,)).fetchone()[0],1000 if symbol=='idle' else 1010)
    def test_changed_and_heartbeat(self):
        self.db.executemany(UPSERT,[('idle',1,2,1000),('idle',1,2,1001),('idle',1,3,1002),('idle',2,3,1003),('idle',2,3,1503)])
        self.assertEqual(self.db.execute('select bid,ask,updated_at_ms from market_tickers').fetchone(),(2,3,1503))
        self.assertEqual(self.db.total_changes,7)
    def test_rollback(self):
        apply(self.db,False)
        self.db.executemany(UPSERT,[('idle',1,2,1000),('idle',1,2,1001)])
        self.assertEqual(self.db.execute('select updated_at_ms from market_tickers').fetchone()[0],1001)
    def test_paper_refused(self):
        self.db.execute('drop table demo_attempts')
        with self.assertRaises(ValueError):apply(self.db,True)
    def test_retention(self):
        dates=[datetime.date(2026,12,26)-datetime.timedelta(days=n) for n in range(365)]
        self.assertTrue(set(dates[:7])<=keep_dates(dates))
        self.assertLessEqual(len(keep_dates(dates)),14)
    def test_rollup(self):
        a,b=[dict(t=i,raw=dict(cpu=10*i,busy=4*i)) for i in [1,61]]
        delta(a,b)
        self.assertEqual(aggregate([a,b])['busy_pct']['mean'],40)


import tempfile, json, zlib
from pathlib import Path
from archive import archive_batch
from maintain import backup,verify

class Storage(unittest.TestCase):
    def test_cold(self):
        with tempfile.TemporaryDirectory() as t,sqlite3.connect(':memory:') as db:
            folder=Path(t)
            db.executescript("""create table candles(symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades,primary key(symbol,interval,timestamp));
                              create table v093_trades(symbol,status);insert into v093_trades values('ABC','ACTIVE');""")
            db.executemany("insert into candles values('ABC','15m',?,1,1,1,1,1,1,1)",[(i,) for i in range(2700)])
            db.commit()
            self.assertEqual(archive_batch(db,folder,'ABC','15m',1000),0)
            db.execute("update v093_trades set status='closed'")
            db.commit()
            self.assertEqual(archive_batch(db,folder,'ABC','15m',100),100)
            self.assertEqual(archive_batch(db,folder,'ABC','15m',1000),100)
            self.assertEqual(archive_batch(db,folder,'ABC','15m',1000),0)
            restored=sorted(r[2] for f in folder.glob('*.zlib') for r in json.loads(zlib.decompress(f.read_bytes())))
            self.assertEqual(restored,list(range(200)))
            self.assertEqual(db.execute('select count(*) from candles').fetchone()[0],2500)
    def test_archive_corruption(self):
        with tempfile.TemporaryDirectory() as t:
            folder=Path(t)
            p=folder/'simulation.db.zst'
            p.write_bytes(b'broken')
            (folder/'manifest.json').write_text(json.dumps({'sha256':{'simulation.db':'x'}}))
            with self.assertRaises(ValueError):verify(folder,folder)
    def test_backup(self):
        if not __import__('shutil').which('zstd'):self.skipTest('server only')
        with tempfile.TemporaryDirectory() as tmp:
            t=Path(tmp)
            for name in ['simulation.db','simulation.retired.sqlite3']:
                db=sqlite3.connect(t/name)
                db.execute('create table native_retired_ob(ob_id)')
                if name=='simulation.db':
                    for table in 'v093_trades v093_trade_events v093_equity_snapshots demo_attempts demo_funding demo_orders candles ob_setups trading_meta'.split():
                        db.execute('create table '+table+'(id)')
                db.commit()
                db.close()
            backup(t,t/'archives')
            backup(t,t/'archives')
            self.assertEqual(len(list((t/'archives').glob('*/manifest.json'))),1)

if __name__=='__main__':unittest.main()
