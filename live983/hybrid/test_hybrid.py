from decimal import Decimal as D
from unittest.mock import patch
import sqlite3
import time
import pytest
import account as ac
from app.strategy.ob_hybrid import Trade
from router import *

SYM='ABC-SWAP-USDT'
C=dict(symbol=SYM,quoteAsset='USDT',marginToken='USDT',inverse=False,status='TRADING',
       contractMultiplier='0.1',minTradePrecision='1',filters=[
         dict(filterType='LOT_SIZE',minQty='0.1',maxQty='100000',stepSize='0.1'),
         dict(filterType='MIN_NOTIONAL',minNotional='0'),dict(filterType='MARKET_TRADING'),
         dict(filterType='PRICE_FILTER',tickSize='0.01')],riskLimits=[dict(maxLeverage='10')])
SPEC=Instrument(C)
R=dict(openMakerFee='0.0002',openTakerFee='0.0008',closeMakerFee='0.0002',closeTakerFee='0.0008')
I={k:dict(status='VALID',direction='BULLISH',distance_percent=1) for k in ['1h','4h','1d']}
S=dict(symbol=SYM,admitted=True,ts=1000,expires_at_ms=90000,native_confirmation_cursor_ms=-900000,
       direction='LONG',entry=9.9,bid=10,ask=10.05)
BOOK=(10,10.05,1000,1000)
B=Balance(1000,D(100),D(100),D(0))


class MockAccount:
    def get(self,path,symbol):
        return [dict(symbolId=symbol,leverage='5',marginType='ISOLATED')]
    def rates(self,symbol):return R
    def funds(self):return B


@pytest.mark.parametrize('n',['5','23.84','30','50','100','500','1000','10000'])
def test_funded(n):
    w=Balance.parse(1000,[dict(coin='USDT',balance=n,availableBalance=n,positionMargin=0,orderMargin=0)],[])
    assert w.budget(1100,D('.001'))==(D(n)/20,D(n)/4)
    q=sizing(SPEC,D(10),w,R,1100)
    assert q==D(n)//4 and q*SPEC.mult*10<=D(n)/4


def test_margin_safety():
    for b in [Balance(1000,D(0),0,0),Balance(1000,D(100),0,0),Balance(1000,D(100),100,46)]:
        with pytest.raises(ValueError):sizing(SPEC,D(10),b,R,1001)
    with pytest.raises(ValueError):sizing(SPEC,D(10),B,R,6100)
    with pytest.raises(KeyError):sizing(SPEC,D(10),B,{},1001)
    with pytest.raises(ValueError):sizing(SPEC,D(1000),B,R,1001)


def test_pnl_no_double_count():
    r=dict(coin='USDT',balance=99,positionMargin=4,orderMargin=1,availableBalance=94)
    p=dict(symbol=SYM,position='10',side='LONG',leverage=5,marginType='ISOLATED',unrealizedPnL='1')
    b=Balance.parse(1000,[r],[p])
    assert b.equity==100 and b.used==5
    with pytest.raises(ValueError):Balance.parse(1000,[r],[p,p])
    with pytest.raises(ValueError):Balance.parse(1000,[dict(r,coupon='3')],[p])


def test_rejected_at_edge():
    ses=Session(sqlite3.connect(':memory:'),MockAccount())
    assert ses.recover({},[],stream_ok=True)
    signal=dict(S,entry=10.04,ob_low=9.99)
    ses.draft(signal,BOOK,lambda:1000,C,I,[],key='deep')
    ses.journal.ack('deep',cid('deep'),'REJECTED',0)
    def retry(b,a):
        return ses.draft(signal,(b,a,1001,1001),lambda:1001,C,I,[],key='deep',retry=True)
    with pytest.raises(ValueError):retry(9.98,9.99)
    assert retry(10,10.04)[2]['timeInForce']=='IOC'

def test_fallback():
    ses=Session(sqlite3.connect(':memory:'),MockAccount())
    with pytest.raises(PermissionError):ses.draft(S,BOOK,lambda:1000,C,I,[],key='a')
    assert ses.recover({},[],stream_ok=True)
    order=ses.draft(S,BOOK,lambda:1000,C,I,[],key='a')
    assert order[2]['price']=='10.04' and order[2]['timeInForce']=='POST_ONLY'
    with pytest.raises(PermissionError):ses.dispatch(order)
    with pytest.raises(ValueError):ses.draft(S,BOOK,lambda:1000,C,I,[],key='a')
    ses.journal.ack('a',cid('a'),'WORKING',0)
    assert ses.journal.query('a',True)[0]=='DELETE'
    def retry(tm,ask):
        return ses.draft(S,(10,ask,tm,tm),lambda:tm,C,I,[],key='a',retry=True)
    with pytest.raises(ValueError):retry(1800,10.05)
    ses.journal.ack('a',cid('a'),'CANCELED',0)
    with pytest.raises(ValueError):retry(16001,10.05)
    assert retry(1001,10.07)[2]['timeInForce']=='IOC'


@pytest.mark.parametrize('side',['LONG','SHORT'])
def test_one_tick(side):
    sig=dict(S,ask=10.01,entry=9 if side=='LONG' else 11,direction=side)
    row=entry(sig,(10,10.01,1000,1000),1000,C,B,R,I,[])
    assert row['timeInForce']=='IOC' and row['slOrderType']=='MARKET'
    assert (D(row['stopLoss'])<10)==(side=='LONG')
    with pytest.raises(ValueError):entry(dict(sig,admitted=False),BOOK,1000,C,B,R,I,[])


def test_restart(tmp_path):
    path=tmp_path/'journal'
    db=sqlite3.connect(path)
    j=Journal(db)
    j.plan('a',entry(S,BOOK,1000,C,B,R,I,[]))
    db.close()
    session=Session(sqlite3.connect(path),MockAccount())
    assert session.journal.query('a')[0]=='GET'
    assert not session.recover({},[],stream_ok=True)
    receipt=dict(clientOrderId=cid('a'),status='CANCELED',executedQty='0',symbol=SYM,side='BUY',positionSide='LONG')
    assert session.recover({cid('a'):receipt},[],stream_ok=True)
    assert not session.recover({},[],stream_ok=False)


def test_partial_protection():
    ses=Session(sqlite3.connect(':memory:'),MockAccount())
    ses.recover({},[],stream_ok=True)
    ses.draft(S,BOOK,lambda:1000,C,I,[],key='a')
    receipt=dict(orderId='3',clientOrderId=cid('a'))
    fill=dict(orderId='3',symbol=SYM,side='BUY',positionSide='LONG',id='1',qty='4',isMaker=True,
        price='10.04',commissionAsset='USDT',commission='.02',makerRebate='.001',realizedPnl='0')
    def execute():
        return ses.verify_after_fill('a',receipt,fill,SPEC.mult,position=4,available=4,covered=0)
    cancel,emergency=execute()
    assert cancel[0]=='DELETE' and emergency[2]['quantity']=='4' and emergency[2]['side']=='SELL'
    assert emergency[2]['type']=='MARKET' and ses.blocked
    assert execute()==[] and ses.journal.totals()==(D('.019'),0,D('-.019'))
    with pytest.raises(ValueError):bind_fill(fill,dict(receipt,orderId=5))
    with pytest.raises(PermissionError):ses.stage_targets('a',SPEC,SYM,'LONG',4,[12],0,[],0,4)


def test_resting_and_partial_tp():
    ses=Session(sqlite3.connect(':memory:'),MockAccount())
    ses.recover({},[],stream_ok=True)
    commands=ses.stage_targets('a',SPEC,SYM,'LONG',80,[11,13,16],0,[12],80,80)
    assert [D(x[2]['quantity']) for x in commands]==[60,10,5]
    assert all(x[2]['timeInForce']=='POST_ONLY' and x[2]['side']=='SELL' for x in commands)
    j=ses.journal
    f=dict(clientOrderId=cid('a-tp1'),symbol=SYM,id=1,qty='20',price='11',side='SELL',positionSide='LONG',
           commissionAsset='USDT',isMaker=True,commission='.01',realizedPnl='1.5')
    j.fill('a-tp1',f,SPEC.mult)
    j.ack('a-tp1',cid('a-tp1'),'CANCELED',20)
    with pytest.raises(ValueError):tp_remainder(j,'a-tp1',39)
    assert tp_remainder(j,'a-tp1',40)[2]['quantity']=='40'
    assert j.totals()[2]==D('1.49')


@pytest.mark.parametrize('long',[True,False])
def test_stop_rules(long):
    side='LONG' if long else 'SHORT'
    s=1 if long else -1
    db=sqlite3.connect(':memory:')
    db.row_factory=sqlite3.Row
    db.execute('create table candles(symbol,interval,timestamp,close)')
    t=Trade('test',SYM,side,100,20,5)
    t.stop=t.initial_stop=100-s*3
    t.ob_edge=100
    t.dynamic={'barriers':[]}
    t.price_tick='0.01'
    t.targets=[100+s*8]
    t.realized_pnl=-.08
    assert evaluate(db,t,1,(t.stop,t.stop,1000,1000),1000)[0]['reason']=='native_initial_live_stop'
    for move,reason in [(2,native.HALF_R_REASON),(5,native.LOCK_REASON)]:
        p=100+s*move
        e=evaluate(db,t,1,(p,p,1001,1001),1001)[0]
        assert e['reason']==reason
    t.target_index=1
    event=evaluate(db,t,1,(t.stop,t.stop,2000,2000),2000)[0]
    assert event['reason']=='native_post_tp_live_stop' and t.status=='ACTIVE'
    assert protective_action(SYM,side,5,5,5,True)['type']=='MARKET'
    with pytest.raises(ValueError):protective_action(SYM,side,5,3,5,True)


def test_gate():
    with patch('account.KILL') as lock,patch('account.http.client.HTTPSConnection') as conn:
        for b in (True,False):
            lock.is_file.return_value=b
            with pytest.raises(PermissionError):LockedBroker().send('POST',ORDER,{})
            with pytest.raises(PermissionError):ac.Reader('fake','fake').get(ORDER)
        with pytest.raises(PermissionError):ac.Reader('fake','fake').get(ac.BAL)
        conn.assert_not_called()


def test_slots():
    p=dict(symbol='XYZ-SWAP-USDT',direction='LONG',entry_price=1,stop_loss=.9,target_index=0)
    with pytest.raises(ValueError):cap(SYM,'LONG',I,[p]*8)
    cap(SYM,'LONG',I,[p]*7+[dict(p,stop_loss=1.1,target_index=1)])


def test_receipt_conflict_and_foreign_position():
    ses=Session(sqlite3.connect(':memory:'),MockAccount())
    ses.recover({},[],stream_ok=True)
    ses.draft(S,BOOK,lambda:1000,C,I,[],key='a')
    ses.journal.ack('a',cid('a'),'CANCELED',0)
    row=dict(clientOrderId=cid('a'),symbol=SYM,positionSide='LONG',side='BUY',status='EXPIRED',executedQty=0)
    with pytest.raises(ValueError):ses.recover({cid('a'):row},[],stream_ok=True)
    assert not ses.recover({},[(SYM,'LONG',1,[],1)],stream_ok=True)
    assert ses.blocked


def test_minimum_and_duplicate_exits():
    ses=Session(sqlite3.connect(':memory:'),MockAccount())
    ses.recover({},[],stream_ok=True)
    for count in (1,2):
        with pytest.raises(ValueError):ses.stage_targets('a',SPEC,SYM,'LONG',count,[11,13],0,[],count,count)
    ses.stage_targets('a',SPEC,SYM,'LONG',80,[11,13],0,[],80,80)
    with pytest.raises(ValueError):ses.stage_targets('b',SPEC,SYM,'LONG',80,[11],0,[],80,80)


def test_comparison():
    from comparison import examine
    ticks={SYM:'.01'}
    r=[1000,SYM,10,10.05,'taker',10.04,'filled','LONG',9.9,20000,1750,10.06]
    assert examine(r,ticks)=='retry_bounds'
    r[-2:]=[1001,10.07]
    assert examine(r,ticks)=='retry_bounds'
    r[-1]=9.9
    assert examine(r,ticks)=='mismatch'
    r[-1]=10.04
    r[4]='maker'
    assert examine(r,ticks)=='passive'


def test_crossing_to_plan(monkeypatch):
    from bridge import decision
    import admission
    from app.trading import breadth
    ses=Session(sqlite3.connect(':memory:'),MockAccount())
    ses.recover({},[],stream_ok=True)
    db=sqlite3.connect(':memory:')
    db.executescript('CREATE TABLE native_retired_ob(ob_id);CREATE TABLE v093_trades(ob_id);CREATE TABLE candles(symbol,interval,timestamp,open,close);')
    db.execute("INSERT INTO candles VALUES(?, '15m', -900000, 9.2, 9.5)", (S['symbol'],))
    setup=dict(S,status=native.PENDING,ob_id='ob',ob_low=9,ob_high=9.9,score=90,direction_score=75,retest_confirmed_at_ms=900)
    monkeypatch.setattr(native.ledger,'signal_score_gate',lambda *a:(True,None))
    monkeypatch.setattr(native.ledger,'get_evaluation_for_source',lambda *a:dict(long_score=70,short_score=30))
    monkeypatch.setattr(native.ledger,'btc_snapshot',lambda *a:dict(intervals=I,long_slots=8))
    monkeypatch.setattr(native.ledger,'_ob_from_row',lambda x:x)
    monkeypatch.setattr(admission,'direction_still_dominant',lambda *a:True)
    def plan(symbol,ob,price,stamp,margin,risk,ctx,price_tick):
        ctx.update(dynamic={'barriers':[]})
        assert margin==5
        return (9.8,[11,12,13],.7),None
    monkeypatch.setattr(admission,'structural_plan',plan)
    def draft():
        return decision(ses,db,setup,(9.8,9.9,990,990),BOOK,lambda:1000,C,1000,[],.25)
    monkeypatch.setattr(breadth,'snapshot',lambda *a:dict(ready=True,blocked=['LONG']))
    with pytest.raises(ValueError,match='BREADTH_35'):draft()
    monkeypatch.setattr(breadth,'snapshot',lambda *a:dict(ready=True,blocked=[]))
    assert draft()['request'][2]['price']=='10.04'
    with pytest.raises(ValueError):draft()


def test_three_lots_keep_a_runner():
    assert [D(q['quantity']) for i,q in targets(SPEC,SYM,'LONG',3,[11,13],0,[])]==[1,1]


def test_fixed_stop_identity():
    from protection import fixed_stop,amendment
    base=dict(symbol=SYM,positionSide='LONG',side='SELL',type='STOP_PROFIT_LOSS_MARKET',
              stopOrderType='STOP_LOSS',stopType='FIXED_STOP',status='ORDER_NEW',origQty='3',
              stopPrice='9',orderId='123',clientOrderId='abc',triggerBy='CONTRACT_PRICE')
    def check(rows,**kw):
        return fixed_stop(rows,SYM,'LONG',3,9,available=kw.pop('available',3),**kw)
    assert check([base])==('123','abc')
    for change in (dict(status='ORDER_NOT_EFFECTIVE'),dict(status='ORDER_FILLED'),dict(origQty=0),
                   dict(origQty=2),dict(side='BUY'),dict(stopPrice=8),dict(triggerBy='MARK_PRICE')):
        with pytest.raises(ValueError):check([dict(base,**change)])
    with pytest.raises(ValueError):check([base,base])
    with pytest.raises(ValueError):check([base],available=1)
    with pytest.raises(ValueError):check([base],old_id='123')
    with pytest.raises(ValueError):amendment(SYM,'LONG',3,2,9,8,'123')
    assert amendment(SYM,'LONG',3,2,9,9,'123')[2]['type']=='STOP_PROFIT_LOSS'


def test_failed_protection_is_urgent():
    ses=Session(sqlite3.connect(':memory:'),MockAccount())
    ses.recover({},[],stream_ok=True)
    order=ses.draft(S,BOOK,lambda:1000,C,I,[],key='a')[2]
    receipt=dict(orderId='3',clientOrderId=cid('a'))
    fill=dict(orderId='3',symbol=SYM,side='BUY',positionSide='LONG',id='1',qty=order['quantity'],isMaker=True,
        price=order['price'],commissionAsset='USDT',commission='.02',realizedPnl='0')
    stop,actions=ses.confirm_entry('a',receipt,fill,SPEC.mult,position=fill['qty'],available=fill['qty'],stops=[])
    assert ses.blocked and stop is None and actions[0][2]['type']=='MARKET'
    with pytest.raises(PermissionError):ses.dispatch(actions[0])


def test_offline_order_envelope():
    from wire import encode
    j=Journal(sqlite3.connect(':memory:'))
    req=j.plan('a',entry(S,BOOK,1000,C,B,R,I,[]))
    for item in [req,j.query('a')]:
        method,path,raw=encode(item,b'dummy-test',1000)
        assert method==item[0] and path==ORDER and raw.count(b'&signature=')==1
        with pytest.raises(PermissionError):LockedBroker().send(method,path,raw)
    with pytest.raises(ValueError):encode(('POST','/withdraw',req[2]),b'test',1000)


def test_stop_cancel_before_market():
    from bridge import exit_decision
    ses=Session(sqlite3.connect(':memory:'),MockAccount())
    ses.recover({},[],stream_ok=True)
    t=Trade('test',SYM,'LONG',100,20,5)
    t.stop=t.initial_stop=97
    t.price_tick='0.01'
    t.target_index=1
    t.stop=101
    t.remaining_quantity=1
    t.dynamic={'barriers':[]}
    j=ses.journal
    ses.stage_targets('t',SPEC,SYM,'LONG',10,[120],0,[],10,10)
    j.ack('t-tp1',cid('t-tp1'),'WORKING',0)
    def run(available):
        return exit_decision(ses,None,t,10,(101,101.1,1000,1000),1000,SPEC,10,available,{}, {0:'t-tp1'})[0]
    assert run(5)[0]=='DELETE'
    assert run(5)[0]=='GET'
    j.ack('t-tp1',cid('t-tp1'),'CANCELED',0)
    assert run(10)[2]['type']=='MARKET'
    assert ses.blocked


def test_live_initial_before_and_at_close():
    db=sqlite3.connect(':memory:')
    db.row_factory=sqlite3.Row
    db.execute('create table candles(symbol,interval,timestamp,close)')
    db.execute("INSERT INTO candles VALUES(?,'15m',0,96)",(SYM,))
    t=Trade('early',SYM,'LONG',100,20,5)
    t.stop=t.initial_stop=97
    for stamp in (800000,900000):
        events=evaluate(db,t,1,(96,96.1,stamp,stamp),stamp)
        assert events[0]['type']=='STOP_LOSS' and events[0]['timestamp']==stamp
        assert events[0]['price']==96 and 'confirmation_15m' not in events[0]

def test_actual_tp_fee_split_and_reason():
    db=sqlite3.connect(':memory:')
    session=Session(db,MockAccount())
    session.recover({},[],stream_ok=True)
    session.stage_targets('x',SPEC,SYM,'LONG',80,[11],0,[],80,80)
    j=session.journal
    key='x-tp1'
    left=number(j.order(key)[1]['quantity'])-10
    f=dict(clientOrderId=cid(key),symbol=SYM,id=1,qty='10',price='11',side='SELL',positionSide='LONG',
           commissionAsset='USDT',isMaker=True,commission='.01',makerRebate='.002',realizedPnl='1')
    j.fill(key,f,SPEC.mult)
    j.ack(key,cid(key),'CANCELED',10)
    tp_remainder(j,key,70)
    k=key+'-remainder'
    g=dict(f,id=2,clientOrderId=cid(k),qty=str(left),isMaker=False,commission='.07',makerRebate='0')
    j.fill(k,g,SPEC.mult)
    assert not j.fill(k,g,SPEC.mult)
    result=Journal(db).exit_cost(key)
    assert result['maker_fee']==D('.008') and result['taker_fee']==D('.07')
    assert result['taker_qty']==SPEC.mult*left
    assert set(result['reasons'])=={'exchange_maker','partial_remainder'}

def test_cycle_auto_retry():
    from lifecycle import Cycle,Unresolved
    from unittest.mock import Mock
    c=Cycle.__new__(Cycle)
    c.session=c.market_db=None
    c.ready=True
    c.makers={}
    c.venue=Mock()
    c.venue.j.done.return_value=0
    setup=dict(S,ob_id='deep')
    def step():
        return c.open(setup,None,BOOK,C,1000,[],clock=lambda:1001)
    with patch('lifecycle.decision') as decide:
        decide.return_value=dict(key='deep-1000',signal=setup,request=(None,None,dict(timeInForce='POST_ONLY')))
        step()
        for state,done in [('UNKNOWN',0),('WORKING',0),('CANCELED',1)]:
            c.venue.j.order.return_value=(None,None,state,done)
            with pytest.raises(Unresolved):step()
        c.venue.j.order.return_value=(None,None,'REJECTED',0)
        decide.return_value=dict(key='deep-1000-ioc',signal=setup,request=(None,None,dict(timeInForce='IOC')))
        step()
        assert decide.call_args.kwargs['retry']==setup and not c.makers
