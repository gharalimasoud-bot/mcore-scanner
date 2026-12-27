"""Run in a disposable build with Paper test_v0980_native.py on PYTHONPATH."""
import pytest
from decimal import Decimal
from types import SimpleNamespace
from test_v0980_native import SYMBOL
from test_v0980_native import fresh, arm_side, cross, setup_row, END, M
from app import demo
from app.core import database
from app.trading import breadth, dynamic, native_execution as ex, v093_service as ledger


@pytest.mark.parametrize('side', ['LONG', 'SHORT'])
@pytest.mark.parametrize('reason', [None, "pass", 'MARKET_BREADTH_35', 'ENTRY_DIR_BELOW_60',
                                     'ENTRY_DIR_ABOVE_80', 'DIRECTION_CAPACITY_FULL',
                                     'PLAN_UNAVAILABLE', 'ENTRY_DISABLED'])
def test_order_requires_paper_admission(fresh, monkeypatch, side, reason):
    fill = reason == 'pass'
    if fill:
        reason = None
    demo.init()
    dynamic.init()
    arm_side(side)
    long = side == 'LONG'
    score = {'ENTRY_DIR_BELOW_60':59, 'ENTRY_DIR_ABOVE_80':81}.get(reason,70)
    monkeypatch.setattr(ledger,'get_evaluation_for_source',lambda *a:{
        'long_score':score if long else 10,'short_score':10 if long else score})
    slots = 0 if reason == 'DIRECTION_CAPACITY_FULL' else 5
    monkeypatch.setattr(ledger,'btc_snapshot',lambda *a:{
        'intervals':{'1h':{'status':'VALID'}},'long_slots':slots,'short_slots':slots})
    monkeypatch.setattr(breadth,'snapshot',lambda *a:dict(
        ready=True,blocked=[side] if reason=='MARKET_BREADTH_35' else []))
    plan = (98,[104],5) if long else (100,[94],5)
    monkeypatch.setattr(ex,'structural_plan',lambda *a: (None if reason=='PLAN_UNAVAILABLE' else plan,None))
    cross(side,END+M+2,enabled=reason!='ENTRY_DISABLED')
    with database.get_db() as db:
        assert db.execute('select count(*) from demo_attempts').fetchone()[0] == int(reason is None)
        assert not db.execute('select 1 from v093_trades').fetchone()
        assert not db.execute('select 1 from native_retired_ob').fetchone()
    if reason:
        assert setup_row()['native_entry_reason']==reason
    elif fill:
        t = END+M
        monkeypatch.setitem(demo.specs,SYMBOL,SimpleNamespace(mult=Decimal(1),
            step=Decimal('.1'),size=lambda *a:(Decimal('2.4'),None)))
        monkeypatch.setitem(demo.health,'spec_ms',demo.now())
        monkeypatch.setitem(demo.books,SYMBOL,dict(t=t+450,b=[[97,100]],a=[[101,100]]))
        cross(side,t+500)
        monkeypatch.setitem(demo.tapes,SYMBOL,[dict(t=t+550,p='99',q='5',ibm=long)])
        for ms in (600,700):
            ex.process_native_books({SYMBOL:(98.9,99,t+ms,t+ms)}, {}, t+ms,True,.25)
        with database.get_db() as db:
            rows=db.execute('select entry_price,initial_quantity from v093_trades').fetchall()
            assert len(rows)==1
            assert tuple(rows[0])==pytest.approx((100.1 if long else 97.9,2.4))
            assert db.execute('select state from demo_orders').fetchone()[0]=='filled'
    else:
        monkeypatch.setattr(demo,'pending',lambda *a:100.1 if long else 97.9)
        monkeypatch.setattr(breadth,'snapshot',lambda *a:dict(ready=True,blocked=[side]))
        cross(side,END+M+500)
        assert setup_row()['native_entry_reason']=='MARKET_BREADTH_35'
        assert not ledger.list_v093_trades()


@pytest.mark.parametrize('sign', [1,-1])
def test_profit_lock_after_maker_entry(sign):
    from app.strategy.ob_hybrid import Trade
    t=Trade('lock','ABC','LONG' if sign==1 else 'SHORT',100,20,5)
    t.stop=t.initial_stop=100-sign*4
    t.realized_pnl=-100*t.initial_quantity*demo.MAKER
    t.dynamic={'barriers':[]}
    t.price_tick='0.01'
    t.targets=[100+sign*8]
    p=100+sign*6
    assert ex.execute_quote(t,(p,p,1,1),1)[0]['reason']==ex.LOCK_REASON
    risk=-t.initial_quantity*ex.net_per_unit(100,t.initial_stop,sign)
    assert not ex.execute_quote(t,(p,p,2,2),2)
    result=ex.execute_quote(t,(t.stop,t.stop,3,3),3)[0]
    assert result['reason']==ex.LOCK_REASON
    assert .5*risk<=result['net_pnl']<.5*risk+.01*t.initial_quantity

@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_immediate_hybrid_route(fresh,monkeypatch,side):
    demo.init()
    dynamic.init()
    arm_side(side)
    long=side=='LONG'
    monkeypatch.setattr(ledger,'get_evaluation_for_source',lambda *a:{
        'long_score':70 if long else 10,'short_score':10 if long else 70})
    monkeypatch.setattr(ledger,'btc_snapshot',lambda *a:{
        'intervals':{'1h':{'status':'VALID'}},'long_slots':5,'short_slots':5})
    monkeypatch.setattr(breadth,'snapshot',lambda *a:dict(ready=True,blocked=[]))
    monkeypatch.setattr(ex,'structural_plan',lambda *a:((98,[104],5) if long else (100,[94],5),None))
    monkeypatch.setitem(demo.specs,SYMBOL,SimpleNamespace(mult=Decimal(1),tick=Decimal('.1'),
        step=Decimal('.1'),size=lambda *a:(Decimal('2.4'),None)))
    monkeypatch.setitem(demo.health,'spec_ms',demo.now())
    cross(side,END+M+2)
    with database.get_db() as db:
        rows=db.execute('select trade_id,entry_price,initial_quantity,realized_pnl from v093_trades').fetchall()
        assert len(rows)==1
        key,p,q,net=rows[0]
        assert p==pytest.approx(100.2 if long else 97.8)
        assert net==pytest.approx(-p*q*demo.TAKER)
        assert ledger._load_trade(key).entry_rate==demo.TAKER
        assert demo.stats()['taker']==pytest.approx(-net)
        assert demo.stats()['maker']==0
