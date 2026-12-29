import pytest
from app.trading import smart_targets as st
from app.trading.native_execution import net_per_unit

@pytest.mark.parametrize('sign',[1,-1])
def test_margin_tick(sign):
    p=st.margin_tp1(100,sign,100+sign*10,'0.01')
    assert net_per_unit(100,p,sign)>=4
    assert net_per_unit(100,p-sign*.01,sign)<4
    for original in (p,100+sign*3):
        assert st.margin_tp1(100,sign,original,'0.01')==original

@pytest.mark.parametrize('sign',[1,-1])
def test_new_entry_only(sign,monkeypatch):
    monkeypatch.setattr(st.st,'atr',lambda rows:3.)
    monkeypatch.setattr(st,'collect_levels',lambda *args:[])
    monkeypatch.setattr(st,'daily_exit_ob',lambda *args:None)
    monkeypatch.setattr(st,'projected_wave',lambda *args:None)
    from types import SimpleNamespace
    daily=[SimpleNamespace(timestamp=i*st.DAY,high=200.,low=1.) for i in range(7)]
    def plan(**kw):
        return st.choose_adaptive_targets([],[],[],daily,None,100,sign,1,1,10,7*st.DAY,price_tick='.01',**kw)
    p,ds,_=plan(dynamic={'filled':0})
    assert len(p)==3 and ds[0]['original_tp1']==100+sign*6
    assert p[0]==st.margin_tp1(100,sign,ds[0]['original_tp1'],'.01')
    assert all(sign*(b-a)>0 for a,b in zip(p,p[1:]))
    assert plan(dynamic={'filled':0,'active_position':True})[0][0]==100+sign*6
    assert plan(dynamic={'filled':1},locked=[dict(price=100+sign*7)])[0][0]==100+sign*7
    monkeypatch.setattr(st,'collect_levels',lambda *args:[st.Level(100+sign*5,'swing','1h',1,12)])
    assert not plan(dynamic={'filled':0})[0]

