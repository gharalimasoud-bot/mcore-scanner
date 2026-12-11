import os
import tempfile
import unittest
from app.core import database
from app.signals.evaluation_repository import init_evaluation_table
from app.watchlist.service import get_watchlist, search_watchlist

class PreservedWatchlistTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.old=database.DB_PATH
        database.DB_PATH=os.path.join(self.tmp.name,"watchlist.sqlite3")
        database.init_db();init_evaluation_table()
        with database.get_db() as db:
            rows=[
                ("AAA-SWAP-USDT",100,70,40,80),
                ("AAA-SWAP-USDT",200,55,45,80),
                ("BBB-SWAP-USDT",100,40,70,90),
            ]
            for symbol,ts,long_score,short_score,coverage in rows:
                db.execute("""INSERT INTO signal_evaluations(symbol,analyzed_at,source_timestamp,btc_bias,decision,long_score,short_score,coverage_percent,scoring_version,evidence_json,long_breakdown_json,short_breakdown_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (symbol,ts,ts,"NEUTRAL","TEST",long_score,short_score,coverage,"test","{}","{}","{}"))
            db.execute("""INSERT INTO candles(symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades)
                VALUES('AAA-SWAP-USDT','1m',200,1,2,1,1.5,1,1,1)""")
    def tearDown(self):
        database.DB_PATH=self.old;self.tmp.cleanup()
    def test_watchlist_uses_latest_evaluation_and_score_threshold(self):
        rows=get_watchlist()
        self.assertEqual([r["symbol"] for r in rows],["BBB-SWAP-USDT"])
        self.assertEqual(rows[0]["best_direction"],"SHORT")
    def test_search_includes_latest_below_threshold_evaluation(self):
        rows=search_watchlist("AAA")
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["long_score"],55)
        self.assertEqual(rows[0]["current_price"],1.5)

if __name__=="__main__":unittest.main()
