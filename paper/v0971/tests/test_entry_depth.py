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

@pytest.mark.parametrize('side,sign,edge',[('LONG',-1,100),('SHORT',1,90)])
def test_retry(side,sign,edge):
    from app.trading.entry_depth import retry, BAR
    import json
    db=sqlite3.connect(':memory:')
    db.executescript('CREATE TABLE candles(symbol,interval,timestamp,close); CREATE TABLE v093_setup_events(id,ob_id,event_type,timestamp_ms,details_json);')
    setup=dict(ob_id='a',symbol='X',direction=side,ob_low=90,ob_high=100,native_entry_reason_at_ms=100)
    score={'long_score':42,'short_score':31}
    def call(t):return retry(db,setup,t,score)
    assert call(BAR)==(None,score,None)
    for ts,v in [(100,63),(200,77)]:
        db.execute("INSERT INTO v093_setup_events VALUES(1,'a','ENTRY_REJECTED',?,?)",(ts,json.dumps(dict(reason='OB_SHALLOW_15_FAST_3M',original_dir=v))))
    assert call(300)[0]=='OB_RETRY_WAIT_CLOSE'
    assert call(BAR)[0]=='OB_RETRY_DATA_GAP'
    for i,d in enumerate((4.99,5,7.5,1,7.51,6)):
        db.execute("INSERT INTO candles VALUES('X','15m',?,?)",(i*BAR,edge+sign*d))
    assert call(BAR)[0]=='OB_RETRY_WAIT_DEPTH'
    for i in (2,3,4):
        reason,ev,info=call(i*BAR)
        assert reason is None and ev[side.lower()+'_score']==63 and info['original_dir']==63
        assert score=={'long_score':42,'short_score':31}
    assert call(5*BAR)[0]==call(6*BAR)[0]=='OB_RETRY_TOO_DEEP'
    db.execute("DELETE FROM candles WHERE timestamp=?",(BAR,))
    assert call(4*BAR)[0]=='OB_RETRY_DATA_GAP'
