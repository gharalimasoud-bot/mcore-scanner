import pytest
from app.trading.smart_targets import Level,rank_targets,trend_points,reaction_points,collect_levels
from app.strategy.ob_hybrid import Candle

def test_threshold_boundaries():
    assert [trend_points(x) for x in (0,1,10,20,30,40)]==[0,1,2,3,4,5]
    assert [reaction_points(x) for x in (0,.5,1,1.5,2,3)]==[0,2,4,6,8,10]

@pytest.mark.parametrize("sign",[1,-1])
def test_rank_order_and_gates(sign):
    levels=[]
    for d in (1,1.8,2.7):
        p=100+sign*d*5
        levels.extend([Level(p,"swing","4h",1,15,10,12,8),Level(p,"ob","1h",1,11),
                       Level(p,"period","1d",1,14),Level(p,"value","1h",1,5),Level(p,"swing","1h",1,12)])
    targets,details=rank_targets(levels,100,sign,2.5,5,5,40)
    assert len(targets)>=1
    assert all(0<x["score"]<=100 for x in details)
    assert all(sign*(b-a)>=2.5 for a,b in zip(targets,targets[1:]))
    assert all(x["net_rr"]>=m for x,m in zip(details,(1,1.5,2)))

def test_no_fabricated_targets():
    assert rank_targets([],100,1,2.5,5,5,40)==([],[])
    assert rank_targets([Level(100.1,"swing","1h",1,12)],100,1,2.5,5,5,40)==([],[])

def test_far_target_rejected():
    assert rank_targets([Level(130,"swing","4h",1,15,10,12,8)],100,1,2.5,5,5,40)==([],[])


from app.trading import smart_targets as c2
from types import SimpleNamespace

@pytest.mark.parametrize("sign",[1,-1])
def test_c2_volatility_discovery_and_fees(monkeypatch,sign):
    monkeypatch.setattr(c2,"projected_wave",lambda *a:None)
    prices,details,reason=c2.fallback_targets([],[],100,sign,2.5,4,5,30)
    assert reason is None
    assert prices==[100+sign*5,100+sign*7.5,100+sign*10]
    assert all(x["source"]=="VOLATILITY" and x["score"] is None for x in details)
    assert all(x["net_rr"]>=r for x,r in zip(details,(1,1.5,2)))

@pytest.mark.parametrize("sign",[1,-1])
def test_c2_path_veto_even_low_score(monkeypatch,sign):
    monkeypatch.setattr(c2,"projected_wave",lambda *a:None)
    prices,_,reason=c2.fallback_targets([Level(100+sign*2,"swing","15m",1,6)],[],100,sign,2.5,4,5,30)
    assert not prices and reason=="C2_PATH_BLOCKED"

def test_c2_risk_not_relaxed(monkeypatch):
    monkeypatch.setattr(c2,"projected_wave",lambda *a:None)
    assert not c2.fallback_targets([],[],100,1,2.5,20,5,30)[0]

@pytest.mark.parametrize("sign",[1,-1])
def test_c2_projected_priority(monkeypatch,sign):
    monkeypatch.setattr(c2,"projected_wave",lambda *a:(100-sign*2,8))
    prices,details,reason=c2.fallback_targets([],[],100,sign,2.5,4,5,30)
    assert reason is None and prices[0]==100+sign*6
    assert all(x["source"]=="PROJECTED" for x in details)

def test_c2_preserves_structural_result(monkeypatch):
    monkeypatch.setattr(c2.st,"atr",lambda *a:5)
    monkeypatch.setattr(c2,"collect_levels",lambda *a:[])
    expected=[105]
    monkeypatch.setattr(c2,"rank_targets",lambda *a:(expected,[{"price":105,"score":80}]))
    monkeypatch.setattr(c2,"fallback_targets",lambda *a:pytest.fail("C1 already qualified"))
    prices,details,reason=c2.choose_adaptive_targets([],[],[],[],None,100,1,2.5,4,30,0)
    assert prices==expected and details[0]["method"]=="STRUCTURAL" and reason is None

def test_c2_missing_daily_blocks_fallback(monkeypatch):
    monkeypatch.setattr(c2.st,"atr",lambda *a:5)
    monkeypatch.setattr(c2,"collect_levels",lambda *a:[])
    assert c2.choose_adaptive_targets([],[],[],[],None,100,1,2.5,4,30,0)[2]=="C2_INCOMPLETE_DAILY_CONTEXT"

def test_c2_raw_extreme_blocks_unconfirmed_level(monkeypatch):
    monkeypatch.setattr(c2.st,"atr",lambda *a:5)
    monkeypatch.setattr(c2,"collect_levels",lambda *a:[])
    monkeypatch.setattr(c2,"projected_wave",lambda *a:None)
    now=10*c2.DAY
    daily=[Candle(i*c2.DAY,98,102,97,100) for i in range(3,10)]
    assert c2.choose_adaptive_targets([],[],[],daily,None,100,1,2.5,4,30,now)[2]=="C2_PATH_BLOCKED"


@pytest.mark.parametrize("sign",[1,-1])
def test_real_projection_candles(sign):
    from app.trading.smart_targets import projected_wave, fallback_targets, st
    rows=[]
    for i,x in enumerate([99,98,94,98,100,104,101,100,98,100,101]):
        price=100+sign*(x-100)
        rows.append(st.Candle(i*3600000,price,price+.1,price-.1,price))
    anchor,wave=projected_wave(rows,sign,100,6)
    assert wave==pytest.approx(10.2)
    prices,details,_=fallback_targets([],rows,100,sign,10,10,6,5)
    assert prices[0]==pytest.approx(anchor+sign*wave)
    assert details[0]["source"]=="PROJECTED"
