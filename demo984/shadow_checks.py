import sqlite3
from decimal import Decimal as D
from types import SimpleNamespace
import pytest
import shadow as s
spec=SimpleNamespace(tick=D('0.1'),step=D('1'),mult=D('1'),size=lambda e,p:(D(2),''))
def book(t,b,a):return dict(t=t,b=[[str(b),'2']],a=[[str(a),'3']])
def test_forward_comparison(tmp_path,monkeypatch):
    for name in ('PAPER','DEMO'):
        monkeypatch.setattr(s,name,str(tmp_path/name))
    monkeypatch.setattr(s,'ROOT',tmp_path)
    now=[1000]
    monkeypatch.setattr(s,'clock',lambda:now[0])
    p=sqlite3.connect(s.PAPER)
    p.executescript("""create table v093_trades(trade_id,ob_id,symbol,direction,entry_price,opened_at_ms,closed_at_ms,initial_quantity,target_index);
        create table ob_setups(ob_id,symbol,expires_at_ms,status,retest_confirmed_at_ms);
        create table v093_trade_events(id,trade_id,timestamp_ms,event_type,price,details_json);
        insert into ob_setups values('k','XYZ',100000,'WAITING_1M_RETEST',500);
        insert into v093_trades values('x','k','XYZ','SHORT',100,2000,null,2,0);""")
    d=sqlite3.connect(s.DEMO)
    d.executescript("""create table demo_routes(ob_id,ts,bid,ask);
        create table demo_evidence(ob_id,ts,eligible_ms);
        create table demo_attempts(ob_id,ts,lag);
        create table v093_trades(ob_id,opened_at_ms,entry_price,closed_at_ms,target_index);
        insert into demo_routes values('k',2000,100,101);
        insert into demo_evidence values('k',2000,2350);
        insert into demo_attempts values('k',2000,0);""")
    study=s.Study()
    now[0]=3000
    monkeypatch.setitem(s.feed.depths,'XYZ',[book(2400,100,101),book(2800,100.3,101)])
    monkeypatch.setitem(s.feed.prints,'XYZ',[dict(t=2600,p='100.2',q='1',ibm=False)])
    study.step({'XYZ':spec})
    data=study.data['x']['models']
    assert [data[m]['state'] for m in 'ABCDE']==['pending','filled','filled','filled','filled']
    assert data['B']['qty']==1
    assert data['E']['qty']==2
    p.executescript("""update v093_trades set closed_at_ms=4000;
        insert into v093_trade_events values(1,'x',3500,'TP1',99,'{"fraction_remaining_closed":0.5}');
        insert into v093_trade_events values(2,'x',4000,'STOP_LOSS',100,'{}');""")
    now[0]=6000
    study=s.Study()
    study.step({'XYZ':spec})
    data=study.data['x']['models']
    assert data['A']['state']=='missed'
    assert data['E']['net']==pytest.approx(1-399*.0008)
    assert data['B']['net']==pytest.approx(.6-100.1*.0002-99.5*.0008)
    with pytest.raises(sqlite3.OperationalError):study.p.execute('delete from v093_trades')

@pytest.mark.parametrize('mode,expected',[('B','missed'),('C','filled')])
def test_expiry(mode,expected):
    o=s.order(mode,100,101,spec,1,1000)
    s.advance(o,mode,spec,1,1000,1500,[book(1400,100,101)],[],D(2),50000)
    s.advance(o,mode,spec,1,1000,20000,[book(19000,99,100)],[dict(t=18000,p='100',q='5',ibm=True)],D(2),50000)
    assert o['state']==expected
def test_reprice():
    o=s.order('D',100,101,spec,1,1000)
    o['cap']='101'
    s.advance(o,'D',spec,1,1000,3000,[book(1400,100,101),book(2800,100,101.1)],[],D(2),50000)
    assert o['limit']=='101.0' and o['eligible']==3150 and 'queued' not in o
