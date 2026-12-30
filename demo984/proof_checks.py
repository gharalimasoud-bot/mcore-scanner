"""Run only from a disposable generated Demo."""
import sqlite3,json,time
from decimal import Decimal as D
from types import SimpleNamespace
import pytest
from app import demo,maker_proof as proof
from app.strategy.ob_hybrid import Trade

@pytest.fixture(autouse=True)
def isolated():
    demo.feed.prints.clear()
    demo.feed.exit_tape.clear()
    demo.feed.depths.clear()
    demo.exit_queue.clear()
    proof.history={}
    proof.prior_tp={}
    proof.review_floor=0
    demo.specs['ABC']=SimpleNamespace(mult=D('1'),step=D('.1'))
    yield

def line(t,q,p=102,side=False,received=None):
    return dict(t=t,q=q,p=p,ibm=side,received=received or t)

def order(ahead=1):
    demo.exit_queue['id',0]=(102,0,350,D(str(ahead)) if ahead is not None else None,'WS')
    return Trade('id','ABC','LONG',100,20,5)

def advance(now):
    proof.advance([('id',0,'ABC','LONG',102,0)],demo.exit_queue,demo.specs,now)

def test_accumulate_and_roll():
    t=order()
    demo.feed.prints['ABC']=(line(400,.8),)
    advance(7000)
    advance(8000)
    demo.feed.prints['ABC']=(line(14000,.5),)
    e=demo.close_exit(t,1,14500,102,.5,0)[2]
    assert e['liquidity']=='mixed' and e['maker_qty']==.3

def test_late_visible():
    t=order(None)
    demo.feed.depths['ABC']=({'t':900,'a':[[102,.1]],'b':[[101,3]]},)
    advance(1000)
    demo.feed.prints['ABC']=(line(800,6),line(1100,.3))
    assert demo.close_exit(t,1,1300,102,.5,0)[2]['maker_qty']==.2

def test_wrong_side_old_and_after():
    t=order(None)
    demo.feed.prints['ABC']=(line(300,8,103),line(400,3,103,True),line(499,8),line(501,4,103))
    assert demo.close_exit(t,1,500,102,.5,0)[2]['fee_reason']=='depth_unknown_no_trade_through'

def test_no_shared_volume_across_tp():
    t=order()
    demo.exit_queue['id',1]=(103,0,350,None,'WS')
    demo.feed.prints['ABC']=(line(450,5,104),)
    assert demo.close_exit(t,1,500,102,.5,0)[2]['maker_qty']==.5
    assert demo.close_exit(t,1,500,103,.5,1)[2]['maker_qty']==0

@pytest.mark.parametrize('side',[1,-1])
@pytest.mark.parametrize('qty,credited',[(.2,.2),(.09,0),(2,.5)])
def test_after_close_reconcile(side,qty,credited):
    t=order(0)
    if side<0:t.direction='SHORT'
    px=102
    pnl,_,e=demo.close_exit(t,side,1000,px,.5,0)
    assert e['liquidity']=='taker'
    e.update(pnl=pnl,fill_quantity=.5)
    db=sqlite3.connect(':memory:')
    db.executescript("""CREATE TABLE v093_trade_events(id integer primary key,trade_id,event_type,timestamp_ms,price,pnl,details_json);
        CREATE TABLE v093_trades(trade_id,realized_pnl,exit_fees,status);
        INSERT INTO v093_trades VALUES('id',2,.08,'STOPPED OUT');
        INSERT INTO v093_trade_events VALUES(2,'id','STOP_LOSS',1010,100,1,'{"net_pnl":2}');""")
    db.execute("insert into v093_trade_events values(1,'id','TP1',1000,102,?,?)",(pnl,json.dumps(e)))
    demo.feed.prints['ABC']=(line(950,qty,px,side<0,1500),line(1001,10,px,side<0),line(970,10,px,side<0,6001))
    assert proof.review(db,3000,.0002,.0008)=={'ABC'}
    for _ in range(2):proof.review(db,6500,.0002,.0008)
    delta=credited*px*.0006
    a,b,status=db.execute('select realized_pnl,exit_fees,status from v093_trades').fetchone()
    assert a==pytest.approx(2+delta) and b==pytest.approx(.08-delta) and status=='STOPPED OUT'
    x,y=[json.loads(row[0]) for row in db.execute('select details_json from v093_trade_events order by id')]
    assert x['maker_qty']==credited and x['pnl']==pytest.approx(pnl+delta)
    assert y['net_pnl']==pytest.approx(a)

def test_stop_bypasses_proof(monkeypatch):
    t=order()
    monkeypatch.setattr(proof,'estimate',lambda *args:pytest.fail('stop must never consult maker state'))
    assert demo.close_exit(t,1,200,99,1)[2]['liquidity']=='taker'

def test_queue_replacement_and_duplicate_prints():
    t=order()
    demo.feed.exit_tape['ABC']=[dict(line(401,.8),v='abc')]*2
    advance(7000)
    assert demo.close_exit(t,1,7030,102,.5,0)[2]['maker_qty']==0
    t=order()
    demo.exit_queue['id',0]=(102,8000,8350,D(0),'WS')
    assert demo.close_exit(t,1,9000,102,.5,0)[2]['maker_qty']==0

def test_prior_tp_not_stop_update():
    t=order(0)
    db=sqlite3.connect(':memory:')
    db.executescript("""create table v093_trade_events(trade_id,event_type,timestamp_ms);
        insert into v093_trade_events values('id','TP1',1000),('id','STOP_UPDATED',2000);""")
    demo.feed.prints['ABC']=(line(800,4),line(1100,.2))
    demo.exit_queue['id',1]=demo.exit_queue.pop(('id',0))
    proof.advance([('id',1,'ABC','LONG',102,0)],demo.exit_queue,demo.specs,8100,db)
    t.exit_watermark=2000
    assert demo.close_exit(t,1,8300,102,.5,1)[2]['maker_qty']==.2
