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
    assert prices==[100+sign*5,100+sign*10,100+sign*15]
    assert all(x["source"]=="VOLATILITY" and x["score"] is None for x in details)
    assert all(x["net_rr"]>=r for x,r in zip(details,(1,1.5,2)))

@pytest.mark.parametrize("sign",[1,-1])
def test_c2_external_swing_veto_even_low_score(monkeypatch,sign):
    monkeypatch.setattr(c2,"projected_wave",lambda *a:None)
    prices,_,reason=c2.fallback_targets([Level(100+sign*2,"swing","4h",1,15)],[],100,sign,2.5,4,5,30)
    assert not prices and reason=="C2_PATH_BLOCKED_SWING_4H"

def test_c2_risk_not_relaxed(monkeypatch):
    monkeypatch.setattr(c2,"projected_wave",lambda *a:None)
    assert c2.fallback_targets([],[],100,1,2.5,25,5,30)[0][0]>110

@pytest.mark.parametrize("sign",[1,-1])
def test_c2_projected_priority(monkeypatch,sign):
    monkeypatch.setattr(c2,"projected_wave",lambda *a:(100-sign*2,8))
    prices,details,reason=c2.fallback_targets([],[],100,sign,2.5,4,5,30)
    assert reason is None and prices[0]==100+sign*6
    assert [x["source"] for x in details]==["PROJECTED","PROJECTED","VOLATILITY"]
    assert details[1]["coefficient"]==1.618

def test_c2_preserves_structural_result(monkeypatch):
    monkeypatch.setattr(c2.st,"atr",lambda *a:5)
    monkeypatch.setattr(c2,"collect_levels",lambda *a:[])
    expected=[105]
    monkeypatch.setattr(c2,"structural_candidates",lambda *a:[dict(price=105,scores=[80,80,80],distance_atr=1)])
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
    assert c2.choose_adaptive_targets([],[],[],daily,None,100,1,2.5,4,30,now)[2]=="C2_PATH_BLOCKED_RANGE_EXTREME_1D"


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

@pytest.mark.parametrize("sign",[1,-1])
@pytest.mark.parametrize("kind,tf,strength,strong",[
    ("poc","1h",4,False),("value","1h",5,False),("swing","15m",6,False),
    ("equal","15m",6,False),("swing","1h",8,False),("swing","4h",8,False),
    ("fvg","1h",7,False),("fvg","4h",9,False),("swing","1h",12,True),
    ("swing","4h",15,True),("ob","1h",11,True),("ob","4h",13,True),
    ("equal","1h",10,True),("equal","4h",8,True),("period","1d",14,True),
    ("period","1w",15,True),("range_extreme","1d",0,True)])
def test_barrier_clearance(sign,kind,tf,strength,strong):
    def plan(distance):
        level=Level(100+sign*distance,kind,tf,1,strength)
        return c2.fallback_targets([level],[],100,sign,1,2,5,10)
    assert bool(plan(5.25)[0]) == (not strong)
    assert plan(5.251)[0][0]==100+sign*5

@pytest.mark.parametrize("sign",[1,-1])
def test_failed_wave_and_nearest_net_price(monkeypatch,sign):
    from math import nextafter
    monkeypatch.setattr(c2,"projected_wave",lambda *a:(100,3))
    prices,details,reason=c2.fallback_targets([],[],100,sign,2,13,5,10)
    assert not reason and details[0]["source"]=="VOLATILITY"
    assert 1<details[0]["distance_atr"]<2 and details[0]["net_rr"]>=1
    prev=nextafter(prices[0],100)
    assert 2*(sign*(prev-100)-c2.FEE_RATE*(100+prev))<13
    risk=10-c2.FEE_RATE*(200+sign*10)
    assert c2.fallback_targets([],[],100,sign,1,risk,5,10)[0][0]==100+sign*10
    assert c2.fallback_targets([],[],100,sign,1,risk+.001,5,10)[1][0]["distance_atr"]>2

def test_short_price_floor():
    assert c2.fallback_targets([],[],5,-1,1,1,5,10)[2]=="C2_NONPOSITIVE_TP1"
    assert c2.fallback_targets([],[],4,-1,1,1,5,10)[2]=="C2_NONPOSITIVE_TP1"

@pytest.mark.parametrize("sign",[1,-1])
def test_native_c2_plan(monkeypatch,sign):
    from app.trading import native_execution as ex
    from app.market import candle_repository
    now=10*c2.DAY
    daily=[Candle(i*c2.DAY,100,120,80,100) for i in range(3,10)]
    monkeypatch.setattr(candle_repository,"load_closed_candles",lambda *a,**kw:daily)
    monkeypatch.setattr(ex,"closed_source",lambda *a:[Candle(0,100,101,99,100)]*60)
    monkeypatch.setattr(c2.st,"atr",lambda *a:2)
    monkeypatch.setattr(c2.st,"confirmed_pivots",lambda *a:[])
    monkeypatch.setattr(c2,"collect_levels",lambda *a:[Level(100+sign,"value","1h",1,5)])
    ob=SimpleNamespace(direction="LONG" if sign==1 else "SHORT",low=98,high=102,created_at=0)
    ctx={"engine":"C2","gap":10}
    plan,reason=ex.structural_plan("TEST",ob,100,now,100,.25,ctx)
    assert reason is None
    stop,targets,risk=plan
    assert stop==pytest.approx(100-sign*2.4)
    assert risk==pytest.approx(-5*ex.net_per_unit(100,stop,sign))
    assert 2<sign*(targets[0]-100)<=4 and 5*ex.net_per_unit(100,targets[0],sign)>=risk

@pytest.mark.parametrize("sign",[1,-1])
def test_three_adaptive_prices(sign):
    from math import nextafter
    prices,details,reason=c2.fallback_targets([],[],100,sign,1,8,5,10)
    assert not reason and len(prices)==3 and details[0]["distance_atr"]>1.5
    for i,p in enumerate(prices):
        prev=nextafter(p,100)
        assert sign*(p-100)>=5*c2.MIN_D[i]
        assert details[i]["net_rr"]>=c2.RR_MIN[i]
        assert (sign*(prev-100)-c2.FEE_RATE*(100+prev))/8<c2.RR_MIN[i]
        if i:
            assert sign*(p-prices[i-1])>=2.5

@pytest.mark.parametrize("sign",[1,-1])
@pytest.mark.parametrize("count",[1,2])
def test_partial_diagnostics(sign,count):
    level=Level(100+sign*(5+count*5+.25),"swing","4h",1,15)
    diag=[]
    prices,_,why=c2.fallback_targets([level],[],100,sign,1,2,5,10,diag)
    assert why is None and len(prices)==count
    assert diag[0]["reason"]=="C2_PATH_BLOCKED_SWING_4H"
    assert [r["target"] for r in diag]==list(range(count+1,4))
    if count==1:
        assert diag[1]["reason"]=="TP2_UNAVAILABLE"

def test_partial_short_positive_only():
    diag=[]
    prices,_,why=c2.fallback_targets([],[],15,-1,1,1,5,10,diag)
    assert not why and len(prices)==2 and all(p>0 for p in prices)
    assert diag[0]["reason"]=="C2_NONPOSITIVE_TP3"

@pytest.mark.parametrize("sign",[1,-1])
def test_no_upper_atr_limit(sign):
    risk=16
    prices,details,_=c2.fallback_targets([],[],100,sign,1,risk,5,10)
    assert len(prices)==3
    for target,cap in zip(details,c2.MAX_D):
        assert target["distance_atr"]>cap


@pytest.mark.parametrize("sign",[1,-1])
def test_three_mixed_sources_and_invalid_extensions(monkeypatch,sign):
    # First two extensions miss the spacing, last extension qualifies only for TP2.
    monkeypatch.setattr(c2,"projected_wave",lambda *a:(100,7))
    candidates=[dict(price=100+sign*5,scores=[75,80,80],distance_atr=1,source="swing")]
    p,t,why=c2.fallback_targets([],[],100,sign,1,3,5,30,candidates=candidates)
    assert not why and [x["method"] for x in t]==["STRUCTURAL","PROJECTED","VOLATILITY"]
    assert t[1]["coefficient"]==1.618
    assert sign*(p[2]-p[1])>=2.5
    assert [x["target"] for x in t]==[1,2,3]


@pytest.mark.parametrize("sign",[1,-1])
def test_projected_then_volatility_and_slot_rr(monkeypatch,sign):
    monkeypatch.setattr(c2,"projected_wave",lambda *a:(100,7))
    p,t,why=c2.fallback_targets([],[],100,sign,1,5,5,30)
    assert not why and [x["method"] for x in t]==["PROJECTED","PROJECTED","VOLATILITY"]
    assert t[-1]["net_rr"]>=2


@pytest.mark.parametrize("sign",[1,-1])
def test_locked_first_target_and_market_price(monkeypatch,sign):
    first=dict(price=100+sign*5,method="LEGACY",target=1)
    mark=100+sign*8
    monkeypatch.setattr(c2,"projected_wave",lambda *a:(100,4))
    p,t,why=c2.fallback_targets([],[],100,sign,1,3,5,-10,
        candidates=[dict(price=mark,scores=[99]*3,distance_atr=1.6)],
        locked=[first],executable=mark)
    assert not why and t[0]==first and len(p)==3
    assert sign*(p[1]-mark)>0 and sign*(p[2]-p[1])>=2.5
    assert all(x["method"]=="VOLATILITY" for x in t[1:])


def test_later_structural_slot_threshold_and_barrier(monkeypatch):
    monkeypatch.setattr(c2,"projected_wave",lambda *a:None)
    candidates=[dict(price=110,scores=[74,70,90],distance_atr=2.)]
    diag=[]
    p,t,_=c2.fallback_targets([Level(112,"swing","4h",1,15)],[],100,1,1,2,5,20,diag,
                              candidates=candidates)
    assert p==[105,110] and t[1]["method"]=="STRUCTURAL"
    assert diag[0]["target"]==3 and diag[0]["barrier_price"]==112
    assert diag[0]["attempts"][0]["reason"]=="SPACING"


@pytest.mark.parametrize("sign",[1,-1])
def test_executable_beyond_old_cap_and_tp3_floor(sign):
    mark=100+sign*19
    first=dict(price=100+sign*5,method="LEGACY",target=1)
    p,t,why=c2.fallback_targets([],[],100,sign,1,2,5,15,locked=[first],executable=mark)
    assert not why and len(p)==3 and sign*(p[1]-mark)>0
    assert t[1]["distance_atr"]>3 and t[2]["distance_atr"]>4
    assert sign*(p[2]-p[1])>=2.5


@pytest.mark.parametrize("sign",[1,-1])
def test_no_method_can_bypass_floor(monkeypatch,sign):
    monkeypatch.setattr(c2,"projected_wave",lambda *a:(100,4))
    c=[dict(price=100+sign*d,scores=[100]*3,distance_atr=d/5) for d in (4,9,14)]
    p,t,_=c2.fallback_targets([],[],100,sign,1,2,5,20,candidates=c)
    assert all(x["distance_atr"]>=i+1 for i,x in enumerate(t))
    assert len(p)==3


@pytest.mark.parametrize("sign",[1,-1])
def test_migration_beyond_executable_uses_visible_increment(sign):
    mark=100+sign*20
    first=dict(price=100+sign*5,method="LEGACY",target=1)
    bound=mark+sign*.01
    p,t,why=c2.fallback_targets([],[],100,sign,1,2,5,15,locked=[first],
                               executable=mark,quote_floor=bound)
    assert not why and p[1]==bound and sign*(p[2]-p[1])>=2.5


@pytest.mark.parametrize("sign,expected", [(1, 101.05), (-1, 101.10)])
def test_toobit_price_grid_rounds_toward_entry(sign, expected):
    from app.exchange.toobit import price_tick, round_exit_price

    tick = price_tick({"filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.05"}]})
    assert round_exit_price(101.076, sign, tick) == expected
    assert round_exit_price(101.10, sign, tick) == 101.10


@pytest.mark.parametrize("sign", [1, -1])
def test_volatility_targets_on_grid_still_meet_floors(sign):
    from app.exchange.toobit import round_exit_price

    prices, details, reason = c2.fallback_targets([], [], 100, sign, 1, 2, 5, 10, price_tick="0.05")
    assert reason is None
    assert len(prices) == 3
    assert all(round_exit_price(price, sign, "0.05") == price for price in prices)
    assert all(item["net_rr"] >= floor for item, floor in zip(details, c2.RR_MIN))


@pytest.mark.parametrize("sign",[1,-1])
def test_lower_swings_do_not_hide_next_veto(sign):
    levels=[Level(100+sign*d,"swing",tf,1,strength)
            for d,tf,strength in [(1,"15m",6),(2,"1h",8)]]
    def plan(rows):
        return c2.fallback_targets(rows,[],100,sign,1,2,5,10,dynamic={"filled":0})
    assert plan(levels)[0] == plan([])[0] != []
    for kind,tf,strength in [('swing','1h',12),('swing','4h',15),('ob','1h',11),('ob','4h',13),('equal','1h',10)]:
        assert plan(levels+[Level(100+sign*3,kind,tf,1,strength)])[2] == (
            "C2_PATH_BLOCKED_"+kind.upper()+"_"+tf.upper())
