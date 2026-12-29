import pytest
from app.trading import dynamic as d, native_execution as ex, smart_targets as st
from app.strategy.ob_hybrid import Trade

@pytest.fixture(params=[1,-1])
def sign(request):
    return request.param


def trade(sign):
    t=Trade("id","TEST","LONG" if sign==1 else "SHORT",100,100,5)
    t.stop=100-sign*4
    t.targets=[100+sign*i for i in range(2,17)]
    t.dynamic=dict(barriers=[],swings=[])
    return t


def test_discovery_continues_after_tenth_atr(sign):
    locked=[]
    for n in range(20):
        policy={"filled":n}
        prices,details,reason=st.fallback_targets([],[],100,sign,1,.4,1,20,
                                                 locked=locked,dynamic=policy)
        assert not reason and len(prices)==n+3
        assert details[:n]==locked[:n]
        assert all(sign*(p-100)>=i+2 for i,p in enumerate(prices))
        assert all(sign*(b-a)>=1 for a,b in zip(prices,prices[1:]))
        locked=details
    assert sign*(prices[-1]-100)>10


def test_methods_and_barrier(sign,monkeypatch):
    barrier=st.Level(100+sign*2.5,"swing","4h",1,15)
    policy={"filled":0}
    monkeypatch.setattr(st,"projected_wave",lambda *a:(100,3.2))
    candidates=[dict(price=100+sign*v,scores=[90]*3,distance_atr=v) for v in (1,2)]
    p,ds,_=st.fallback_targets([barrier],[],100,sign,1,.5,1,20,
                               candidates=candidates,dynamic=policy)
    assert [x["method"] for x in ds]==["STRUCTURAL","PROJECTED","PROJECTED"]
    assert d.partial(p,0,sign,policy["barriers"])==.75
    assert d.partial(p,1,sign,policy["barriers"])==.5
    veto=st.Level(100+sign*1.9,"swing","4h",1,15)
    p,_,r=st.fallback_targets([veto],[],100,sign,1,.5,1,20,candidates=candidates,dynamic=policy)
    assert not p and r=="C2_PATH_BLOCKED_SWING_4H"


def test_executable_partials_and_trailing(sign):
    t=trade(sign)
    t.dynamic.update(barriers=[100+sign*3.5],swings=[100+sign*1.5,100+sign*3.2])
    for i,p in enumerate(t.targets):
        stamp=100+i
        book=(p,p+.1,stamp,stamp) if sign==1 else (p-.1,p,stamp,stamp)
        before=t.remaining_quantity
        events=ex.execute_quote(t,book,stamp)
        assert events[0]["price"]==p
        assert t.remaining_quantity==before*(.25 if i==1 else .5)
        assert t.status=="ACTIVE"
        if i<2:
            assert t.stop==pytest.approx(100*(sign+ex.FEE_RATE)/(sign-ex.FEE_RATE))
        elif i==2:
            assert t.stop==100+sign*1.5
        elif i==4:
            assert t.stop==100+sign*3.2
        else:
            assert t.stop==t.targets[i-3]
    assert not ex.execute_quote(t,book,stamp)
    assert not d.tighten(t,stamp,[])


def test_quote_gap_and_dust(sign):
    t=trade(sign)
    t.remaining_quantity=1e-13
    p=t.targets[-1]
    ev=ex.execute_quote(t,(p,p,1,1),1)
    assert len([e for e in ev if e["type"].startswith("TP")])==15
    assert t.remaining_quantity==1e-13*.5**15 and t.status=="ACTIVE"


def test_no_retro_fill_or_stop_delay(sign):
    t=trade(sign)
    t.dynamic.update(new_from=1,effective=100)
    p=t.targets[2]
    ex.execute_quote(t,(p,p,100,100),100)
    assert t.target_index==1
    assert ex.execute_quote(t,(p,p,101,101),101)[0]["type"]=="TP2"
    assert t.target_index==3
    for confirmation in (None,{"confirmed_at_ms":90}):
        t=trade(sign)
        t.dynamic.update(new_from=0,effective=110)
        p=t.stop if confirmation else 100-sign*10
        ev=ex.execute_quote(t,(p,p,100,100),100,confirmation)
        assert ev[0]["type"]==("STOP_LOSS" if confirmation else "HARD_LOSS_25_PERCENT_MARGIN")


def test_no_loosen_and_no_false_barriers(sign):
    t=trade(sign)
    t.target_index=4
    t.stop=100+sign*2.8
    assert not d.tighten(t,10,[100+sign*2.1])
    assert d.partial(t.targets,0,sign,t.targets)==.5
    assert d.partial(t.targets,14,sign,[100+sign*17])==.5


def test_closed_swings_only(sign,monkeypatch):
    from types import SimpleNamespace
    pivots=[SimpleNamespace(kind=kind,price=price,pivot_timestamp=ts,confirmed_timestamp=confirmed)
            for kind,price,ts,confirmed in [("LOW",101,40,90),("HIGH",99,40,90),
                ("LOW",102,45,101),("HIGH",98,45,101),("LOW",103,5,80),("HIGH",97,5,80)]]
    monkeypatch.setattr(ex.structure,"confirmed_pivots",lambda *a:pivots)
    assert d.closed_swings(dict(direction=trade(sign).direction,opened_at_ms=10),[],100)==[100+sign]


def test_queued_book_precedes_new_evidence(sign):
    t=trade(sign)
    t.dynamic.update(bucket=1,barriers=[100+sign*2.5],previous=dict(barriers=[],swings=[]))
    p=t.targets[0]
    ex.execute_quote(t,(p,p,ex.M15-1,ex.M15),ex.M15)
    assert t.remaining_quantity==t.initial_quantity*.5


def test_real_refresh_and_locked_prefix(sign,monkeypatch):
    from app.strategy.ob_hybrid import Candle
    import json
    now=20*st.DAY
    row=dict(symbol="X",trade_id="k",entry_price=100,initial_quantity=5,initial_stop=100-sign*2,
             opened_at_ms=now-5*st.TF["1h"],targets_json=json.dumps([100+sign*5,100+sign*5.2]),
             target_index=1,direction=trade(sign).direction)
    def series(tf):
        size=st.TF[tf]
        return [Candle(now-i*size,100,101,99,100) for i in range(60,0,-1)]
    monkeypatch.setattr(d.migration,"closed_source",lambda symbol,tf,*args:series(tf))
    monkeypatch.setattr(d.migration,"load_closed_candles",lambda *a,**kw:series("1d"))
    monkeypatch.setattr(d.migration,"compute_evaluation",lambda *a:dict(
        long_score=50+sign*10,short_score=50-sign*10,target_profile=None))
    activation=dict(initial_risk=-5*ex.net_per_unit(100,row["initial_stop"],sign))
    methods=["PROJECTED","STRUCTURAL"]
    flagged = {"rebuild_pending":st.TARGET_POLICY}
    rebuilt,updated=d.prepare(row,activation,methods,flagged,now,100+sign*5)
    assert rebuilt["targets"][0]==100+sign*5 and len(rebuilt["targets"])==4
    assert sign*(rebuilt["targets"][1]-100)>5.2
    assert updated["target_policy"]==st.TARGET_POLICY and "rebuild_pending" not in updated
    data,policy=d.prepare(row,activation,methods,None,now,100+sign*5)
    assert data["targets"][0]==100+sign*5 and data["target_details"][0]["method"]=="PROJECTED"
    assert len(data["targets"])==4 and sign*(data["targets"][1]-data["targets"][0])>=2
    row.update(targets_json=json.dumps(data["targets"]),target_index=2)
    more,_=d.prepare(row,activation,[x["method"] for x in data["target_details"]],policy,now,data["targets"][1])
    assert more["targets"][:-1]==data["targets"] and len(more["targets"])==5


def test_entry_veto_is_not_an_active_exit_veto(sign):
    levels=[st.Level(100+sign,"swing","4h",1,15)]
    args=(levels,[],100,sign,1,.4,1,20)
    assert st.fallback_targets(*args,dynamic={"filled":0})[2]=="C2_PATH_BLOCKED_SWING_4H"
    policy=dict(filled=0,active_position=True)
    prices,_,_=st.fallback_targets(*args,dynamic=policy)
    assert len(prices)==3 and sign*(prices[0]-100)>=2
    assert policy["barriers"]==[100+sign]


def test_recover_only_audited_uncrossed_first(sign,monkeypatch):
    import json,sqlite3
    from app.strategy.ob_hybrid import Candle
    now=20*st.DAY
    first=100+sign*3
    row=dict(symbol="X",trade_id="k",ob_id="o",entry_price=100,initial_quantity=5,
             initial_stop=100-sign*2,opened_at_ms=now-5*st.TF["1h"],targets_json="[]",
             target_index=0,direction=trade(sign).direction)
    db=sqlite3.connect(":memory:")
    db.execute("create table v093_setup_events(id integer primary key,ob_id,event_type,details_json)")
    assert d.removed_first(db,row) is None
    event=dict(trade_id="k",target_index=0,old_targets=[first],old_methods=["PROJECTED"],
               targets=[],reason="C2_PATH_BLOCKED_SWING_1H")
    db.execute("insert into v093_setup_events values(1,'o','DYNAMIC_TARGETS_UPDATED',?)",(json.dumps(event),))
    prior=d.removed_first(db,row)
    assert prior==(first,"PROJECTED")
    assert d.removed_first(db,dict(row,target_index=1)) is None
    assert d.removed_first(db,dict(row,trade_id="other")) is None
    def series(tf):
        return [Candle(now-i*st.TF[tf],100,101,99,100) for i in range(60,0,-1)]
    monkeypatch.setattr(d.migration,"closed_source",lambda symbol,tf,*args:series(tf))
    monkeypatch.setattr(d.migration,"load_closed_candles",lambda *a,**kw:series("1d"))
    monkeypatch.setattr(d.migration,"compute_evaluation",lambda *a:dict(
        long_score=50+sign*10,short_score=50-sign*10,target_profile=None))
    activation=dict(initial_risk=-5*ex.net_per_unit(100,row["initial_stop"],sign))
    data,_=d.prepare(row,activation,[],{},now,100,prior)
    assert data["targets"][0]==first and data["target_details"][0]["method"]=="PROJECTED"
    assert sign*(data["targets"][1]-first)>=2
    assert data["changes"][0]["reason"]=="PRESERVED_ACTIVE_TP1"
    for mark in (first,first+sign):
        new,_=d.prepare(row,activation,[],{},now,mark,prior)
        assert sign*(new["targets"][0]-mark)>0
    existing=dict(row,targets_json=json.dumps([first]))
    kept,_=d.prepare(existing,activation,["PROJECTED"],None,now,100)
    assert kept["targets"][0]==first


@pytest.mark.parametrize("kind,tf,strength,allowed", [
    ("ob","1d",0,True), ("ob","4h",13,True), ("swing","4h",15,True),
    ("period","1d",14,True), ("period","1w",15,True),
    ("swing","4h",8,False), ("swing","1h",12,False), ("ob","1h",11,False),
    ("equal","4h",15,False), ("equal","1h",10,False), ("range_extreme","1d",0,False),
    ("fvg","4h",9,False)])
def test_exit_only_barriers(sign,kind,tf,strength,allowed):
    level=st.Level(100+sign*2.5,kind,tf,1,strength)
    policy={"filled":0,"active_position":True}
    st.fallback_targets([level],[],100,sign,1,.4,1,20,dynamic=policy)
    assert d.partial([100+sign*2,100+sign*3],0,sign,policy["barriers"]) == (.75 if allowed else .5)


def test_daily_ob_closed_opposite_and_exit_only(sign):
    def bar(i,o,h,l,c):
        if sign < 0:
            o,h,l,c = 200-o,200-l,200-h,200-c
        return st.st.Candle(i*st.DAY,o,h,l,c,1)
    rows=[bar(i,100,101,99,100) for i in range(24)]
    rows[18]=bar(18,100,101,93,99)
    rows[22]=bar(22,102,105,101,104)
    rows[23]=bar(23,103,104,89,90)
    now=24*st.DAY
    level=st.daily_exit_ob(rows,sign,now)
    assert level and level.price==100+sign
    assert st.daily_exit_ob(rows,-sign,now) is None
    assert st.daily_exit_ob(rows,sign,now-1) is None
    policy={"filled":0}
    args=([],[],100,sign,1,.4,1,20)
    assert st.fallback_targets(*args,dynamic=policy,daily_ob=level)==st.fallback_targets(*args,dynamic={"filled":0})
    assert policy["barriers"]==[100+sign]
    assert d.partial([100+.5*sign,100+2*sign],0,sign,policy["barriers"])==.75
    rows.append(bar(24,100,107,99,106))
    assert st.daily_exit_ob(rows,sign,now+st.DAY) is None

def test_projected_first_and_dynamic_floors(sign, monkeypatch):
    candidates = [dict(price=100+sign*v, scores=[score]*3, distance_atr=v)
                  for v,score in [(2,75),(3,70),(4,79),(5,80)]]
    def run():
        return st.fallback_targets([],[],100,sign,1,.4,1,20,
                                   candidates=candidates,dynamic={"filled":0})[1]
    monkeypatch.setattr(st,"projected_wave",lambda *a:(100,2.5))
    assert run()[0]["method"]=="PROJECTED"
    monkeypatch.setattr(st,"projected_wave",lambda *a:None)
    assert [x["score"] for x in run()]==[80,None,None]
    for x in candidates:
        x["scores"]=[0,0,0]
    for x,band,score in zip(candidates,[0,1,2,2],[75,70,79,80]):
        x["scores"][band]=score
    assert [x["score"] for x in run()]==[75,70,80]


def test_half_r_before_tp1(sign):
    t = trade(sign)
    t.initial_stop = t.stop
    t.price_tick = '0.01'
    t.targets = [100+sign*8]
    t.realized_pnl = -t.entry*t.initial_quantity*ex.FEE_RATE
    t.ob_edge = 100-sign*.25
    def quote(move, stamp, confirmed=None):
        p = t.entry+sign*move
        return ex.execute_quote(t,(p,p,stamp,stamp),stamp,confirmed)
    assert not quote(2.1,1)
    events = quote(2.5,2)
    assert [e["reason"] for e in events] == [ex.HALF_R_REASON]
    assert t.stop == t.ob_edge
    assert t.target_index == 0 and t.initial_quantity == t.remaining_quantity
    assert not ex.ledger.native_capacity_released(t.direction,t.entry,t.stop,0)
    assert not quote(3,3)
    assert not quote(-.1,4,{"confirmed_at_ms":3})
    assert not ex.execute_quote(t,(99,101,5,5),6000)
    event = quote(-.25,6)[0]
    assert event["type"]=="STOP_LOSS" and event["price"] == t.ob_edge
    assert "confirmation_15m" not in event
    assert t.remaining_quantity==0


def test_half_r_replay_confirmation(sign):
    import sqlite3
    from app.trading.half_r_replay import decide
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE candles(symbol,interval,timestamp,open,high,low,close)")
    step = ex.M15
    def bar(i,o,h,l,c):
        db.execute("INSERT INTO candles VALUES('X','15m',?,?,?,?,?)",(i*step,o,h,l,c))
    for j in range(24):
        bar(j,100.,100.01,99.99,100.)
    bar(24,100.,104.,96.,100.+sign)
    bar(25,100.,101.,99.,100.-sign)
    bar(26,100.-sign,101.,99.,100.)
    row=dict(opened_at_ms=24*step,closed_at_ms=None,cycle_number=1,recovery_activated_at_ms=None,
             direction=trade(sign).direction,target_index=0,entry_price=100,initial_quantity=1,
             initial_stop=100-sign*4,symbol="X")
    import json
    events=[dict(event_type="INITIAL_STOP_SET",details_json=json.dumps(
        dict(risk=-ex.net_per_unit(100,row["initial_stop"],sign))))]
    mark=dict(first=24*step,high=3)
    assert decide(db,row,events,None,27*step)[0]=="skip_coverage"
    assert decide(db,row,events,mark,25*step)[0]=="armed"
    result,(_,event)=decide(db,row,events,mark,27*step)
    assert result=="exit" and event["timestamp"]==26*step
    assert event["price"]==pytest.approx(100-sign*1.01)


def test_ob_live_gap_and_tp1_handoff(sign):
    t = trade(sign)
    t.initial_stop = t.stop
    t.ob_edge = 100-sign*.25
    t.targets = [100+sign*8,100+sign*10]
    p = 100+sign*3
    ex.execute_quote(t,(p,p,1,1),1)
    assert ex.live_ob_stop(t)
    from copy import deepcopy
    other = deepcopy(t)
    hit = t.ob_edge-sign*.3
    book = (hit,hit+1,2,2) if sign==1 else (hit-1,hit,2,2)
    assert ex.execute_quote(t,book,2)[0]["price"] == hit
    tp = other.targets[0]
    ex.execute_quote(other,(tp,tp,2,2),2)
    assert not ex.live_ob_stop(other)
    assert ex.ledger.native_capacity_released(other.direction,other.entry,other.stop,1)
    assert ex.execute_quote(other,(hit,hit,3,3),3)[0]["reason"]=="native_post_tp_live_stop"


def test_ob_replay_skips_pre_arm_wick_and_future_bar():
    from app.trading.ob_edge_replay import first_touch
    rows = [[0,60,101,103,98,102],[60,60,102,103,99,101]]
    assert first_touch(rows,10,110,100,1,.01) is None
    assert first_touch(rows,10,120,100,1,.01) == (119,99.99,60)


def test_lock_exact_net_boundary_and_touch(sign):
    t = trade(sign)
    t.stop = t.initial_stop = 100-sign*4
    t.targets = [100+sign*10]
    t.ob_edge = 100-sign*.25
    t.price_tick = '0.01'
    t.realized_pnl = -100*t.initial_quantity*ex.FEE_RATE
    risk = -t.initial_quantity * ex.net_per_unit(t.entry,t.initial_stop,sign)
    trigger = ex.threshold_price(100,sign,t.initial_quantity,t.realized_pnl,1.25*risk)
    def quote(p,stamp):
        b = (p,p+.1) if sign==1 else (p-.1,p)
        return ex.execute_quote(t,(*b,stamp,stamp),stamp)
    assert quote(trigger-sign*.001,1)[0]["reason"] == ex.HALF_R_REASON
    assert quote(trigger,2)[0]["reason"] == ex.LOCK_REASON
    assert ex.live_ob_stop(t) and not t.target_index
    assert not ex.ledger.native_capacity_released(t.direction,t.entry,t.stop,0)
    assert not quote(t.stop,2)
    assert not quote(trigger+sign,3)
    assert ex.confirmed_stop_close(None,t,0,4) is None
    assert t.initial_quantity*ex.net_per_unit(100,t.stop-sign*.01,sign) < .5*risk
    event = quote(t.stop,4)[0]
    assert event["reason"]==ex.LOCK_REASON and event["net_pnl"]>=.5*risk
    assert event["profit_stop"] == t.stop and "confirmation_15m" not in event


@pytest.mark.parametrize('barrier', [True,False])
def test_profit_lock_tp_priority_and_handoff(sign,barrier):
    from copy import deepcopy
    t=trade(sign)
    t.initial_stop=t.stop
    t.ob_edge=100-sign*.25
    t.targets=[100+sign*8,100+sign*10]
    t.dynamic['barriers']=[100+sign*9] if barrier else []
    direct=deepcopy(t)
    def quote(obj,move,stamp):
        p=100+sign*move
        return ex.execute_quote(obj,(p,p,stamp,stamp),stamp)
    assert quote(direct,8,1)[0]['type']=='TP1'
    assert quote(t,6,1)[0]['reason']==ex.LOCK_REASON
    old=t.stop
    assert quote(t,8,2)[0]['fraction_remaining_closed']==(.75 if barrier else .5)
    assert not ex.live_ob_stop(t) and t.stop==old
    assert ex.ledger.native_capacity_released(t.direction,t.entry,t.stop,1)
    assert quote(t,0,3)[0]["reason"]=="native_post_tp_live_stop"
