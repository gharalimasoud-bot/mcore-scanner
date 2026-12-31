import sqlite3
import pytest
from app.trading.entry_depth import check

@pytest.mark.parametrize('side,edge,limit', [('LONG',99,98.5),('SHORT',91,91.5)])
def test_exact_gate(side,edge,limit):
    db=sqlite3.connect(':memory:')
    db.executescript("CREATE TABLE candles(symbol,interval,timestamp,close);INSERT INTO candles VALUES('X','15m',900000,95)")
    setup=dict(symbol='X',ob_high=100,ob_low=90,direction=side,retest_confirmed_at_ms=900000)
    assert check(db,setup,900001)=='OB_DEPTH_MISSING'
    db.execute("INSERT INTO candles VALUES('X','15m',0,?)",(edge,))
    assert check(db,setup,1079999)=='OB_SHALLOW_15_FAST_3M'
    assert check(db,setup,1080000) is None
    db.execute("UPDATE candles SET close=? WHERE timestamp=0",(limit,))
    assert check(db,setup,900001) is None
