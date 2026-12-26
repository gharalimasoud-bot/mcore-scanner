"""Run in native mode with the existing DB schema and market repository."""
import math
import pytest
from app.strategy.native_mode import NATIVE
from app.core import database
from app.trading import v093_service as service
from app.trading import dynamic, native_setups as native
from app.strategy.ob_hybrid import OrderBlock, build_hourly_ob
from app.signals.market_analyzer import analyze_symbol
from app.signals.evaluation_repository import get_evaluation_for_source
from app.market.candles import INTERVAL_MS

pytestmark = pytest.mark.skipif(not NATIVE, reason="Native mode integration tests")

H = native.HOUR
M = native.M15
END = 300*24*H
SYMBOL = "BTC-SWAP-USDT"

@pytest.fixture
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(database,"DB_PATH",tmp_path/"native.db")
    database.init_db()
    service.init_v093_schema()
    native.init_native_setup_schema()
    if dynamic.enabled():
        dynamic.init()
    return tmp_path

def add(tf,ts,close=99,high=101,low=97,op=99):
    with database.get_db() as db:
        db.execute("""INSERT OR REPLACE INTO candles(symbol,interval,timestamp,open,
            high,low,close,volume,quote_volume,trades) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (SYMBOL,tf,ts,op,high,low,close,10,1000,3))

def history():
    for tf in ("15m","1h","4h","1d"):
        d=INTERVAL_MS[tf]
        with database.get_db() as db:
            rows=[]
            for i in range(120):
                p=100+i*.08+3*math.sin(i/5)
                rows.append((SYMBOL,tf,END-(120-i)*d,p-.1,p+.8,p-.8,p,10,p*10,3))
            db.executemany("INSERT INTO candles VALUES(?,?,?,?,?,?,?,?,?,?)",rows)

def pending():
    with database.get_db() as db:
        db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,
          entry,score,score_json,created_at_ms,expires_at_ms,bos_swing_price,status,
          native_confirmation_cursor_ms,direction_score,five_min_confirmed_at_ms)
          VALUES('ob',?,'LONG',100,98,100,70,'{}',?,?,105,?,?,70,?)""",
          (SYMBOL,END,END+native.TTL,native.PENDING,END-M,END))

def setup_row():
    with database.get_db() as db:
        return dict(db.execute("SELECT * FROM ob_setups WHERE ob_id='ob'").fetchone())

def test_native_exact_source_score_contract(fresh):
    history()
    result=analyze_symbol(SYMBOL,END)
    assert result["status"]=="EVALUATED"
    assert result["source_timestamp"]==END-H
    assert result["evidence"]["multi_timeframe"]["components"]["structure_4h"]["status"]=="VALID"
    assert result["evidence"]["rsi_divergence"]["timeframe"]=="1h/4h"
    row=get_evaluation_for_source(SYMBOL,END-H)
    assert row["source_timestamp"]==END-H and row["analyzed_at"]==END
    assert 0<=row["long_score"]<=100
    assert isinstance(row["long_breakdown"],dict)

def test_scan_warmup_and_new_hour(fresh,monkeypatch):
    history()
    assert native.scan_hourly([SYMBOL],END,END+1)==0
    assert service._runtime_cursor(SYMBOL,"1h")==END-H
    add("1h",END)
    for i in range(4): add("15m",END+i*M)
    monkeypatch.setattr(service,"get_evaluation_for_source",lambda *a:{"long_score":70,"long_breakdown":{"mtf":1}})
    monkeypatch.setattr(native,"build_hourly_ob",lambda *a,**k:OrderBlock("ob",SYMBOL,"LONG",100,98,END+H,105,70,{}))
    assert native.scan_hourly([SYMBOL],END+H,END+1)==1
    row=setup_row()
    assert row["created_at_ms"]==END+H
    assert row["native_confirmation_cursor_ms"]==END+H-M
    assert row["expires_at_ms"]==END+H+native.TTL
    assert native.scan_hourly([SYMBOL],END+H,END+1)==0

def test_missing_evaluation_does_not_advance_cursor(fresh,monkeypatch):
    history()
    monkeypatch.setattr(service,"get_evaluation_for_source",lambda *a:None)
    assert native.scan_hourly([SYMBOL],END,END-1)==0
    assert service._runtime_cursor(SYMBOL,"1h") is None

def test_15m_confirmation_requires_later_closed_bar(fresh):
    pending()
    add("15m",END-M)
    add("15m",END)
    assert native.confirm_hourly(END)==0
    assert setup_row()["retest_confirmed_at_ms"] is None
    assert native.confirm_hourly(END+M)==1
    assert setup_row()["retest_confirmed_at_ms"]==END+M
    assert native.confirm_hourly(END+M)==0
    assert setup_row()["touch_count"]==0

def test_confirmation_gap_blocks_and_15m_does_not_replace_hourly_close(fresh):
    pending()
    add("15m",END+M)
    assert native.confirm_hourly(END+2*M)==0
    assert setup_row()["retest_confirmed_at_ms"] is None
    add("15m",END,close=97.5)
    native.confirm_hourly(END+2*M)
    assert setup_row()["status"]==native.PENDING
    assert setup_row()["retest_confirmed_at_ms"]==END+2*M

def test_setup_expiry(fresh):
    pending()
    native.confirm_hourly(END+native.TTL)
    assert setup_row()["status"]=="EXPIRED"

def test_empty_hourly_input():
    assert build_hourly_ob(SYMBOL,candles_1h=[],candles_15m=[],candles_4h=[]) is None


from app.trading.native_execution import entry_quote, execute_quote, quote_valid, LEVERAGE, structural_plan
from app.strategy.ob_hybrid import Trade
from app.trading.paper_risk import slot_allocation, FEE_RATE

def test_main_and_lab_entry_distinction(fresh):
    pending()
    add("15m",END)
    native.confirm_hourly(END+M)
    s=setup_row()
    stamp=END+M+2
    previous=(99.4,99.5,stamp-1,stamp-1)
    current=(100.1,100.2,stamp,stamp)
    assert entry_quote(s,previous,current,stamp)==100.2
    assert entry_quote(s,previous,current,stamp,lab=True) is None
    s["native_mss_at_ms"]=stamp-1
    s["native_mss_level"]=100.05
    assert entry_quote(s,previous,current,stamp,lab=True)==100.2
    assert entry_quote(s,previous,current,stamp+5001) is None

def test_native_trade_uses_original_ledger_accounting():
    t=Trade("id",SYMBOL,"LONG",100,50,LEVERAGE)
    t.initial_stop=t.stop=98
    t.targets=[104,108,112]
    t.realized_pnl=-100*t.initial_quantity*FEE_RATE
    t.stop_updates=[{"stop":98,"timestamp":0,"reason":"native_structural_initial_stop"}]
    e=execute_quote(t,(104,104.1,1,1),1)
    assert [x["type"] for x in e]==["TP1","STOP_UPDATED"]
    assert t.remaining_quantity==pytest.approx(t.initial_quantity*.5)
    assert t.stop>100
    execute_quote(t,(108,108.1,2,2),2)
    assert t.remaining_quantity==pytest.approx(t.initial_quantity*.25)
    execute_quote(t,(112,112.1,3,3),3)
    assert t.status=="TARGET HIT"
    assert t.remaining_quantity==0
    assert t.realized_pnl==pytest.approx(1.25*4+.625*8+.625*12-.2-(1.25*104+.625*108+.625*112)*FEE_RATE)

def test_hard_loss_uses_executable_bid():
    t=Trade("id",SYMBOL,"LONG",100,50,LEVERAGE)
    t.initial_stop=t.stop=90
    t.targets=[110,120,130]
    t.realized_pnl=-100*t.initial_quantity*FEE_RATE
    e=execute_quote(t,(94,94.1,1,1),1)
    assert e[0]["type"]=="HARD_LOSS_25_PERCENT_MARGIN"
    assert e[0]["price"]==94 and t.remaining_quantity==0
    assert t.realized_pnl < -12.5

@pytest.mark.parametrize("daily,four_hour,hour,expected", [
    ("BULLISH", "BULLISH", "BULLISH", (8, 2)),
    ("BULLISH", "BULLISH", "BEARISH", (5, 5)),
    ("BULLISH", "BEARISH", "BULLISH", (6, 4)),
    ("BULLISH", "BEARISH", "BEARISH", (4, 6)),
    ("BEARISH", "BULLISH", "BULLISH", (6, 4)),
    ("BEARISH", "BULLISH", "BEARISH", (4, 6)),
    ("BEARISH", "BEARISH", "BULLISH", (5, 5)),
    ("BEARISH", "BEARISH", "BEARISH", (2, 8)),
])
def test_native_slots(daily, four_hour, hour, expected):
    intervals = {
        tf: {"status": "VALID", "direction": direction}
        for tf, direction in zip(("1d", "4h", "1h"), (daily, four_hour, hour))
    }
    intervals["1h"]["distance_percent"] = 1
    slots = slot_allocation(intervals)
    assert (slots["long_slots"], slots["short_slots"]) == expected
    assert slots["long_slots"] + slots["short_slots"] == 10


@pytest.mark.parametrize("hour", [
    {"status": "VALID", "direction": "NEUTRAL"},
    {"status": "MISSING"},
    {"status": "INVALID"},
    None,
])
def test_native_slots_fallback(hour):
    intervals = {tf: {"status": "VALID", "direction": "BULLISH"} for tf in ("1d", "4h")}
    if hour is not None:
        intervals["1h"] = hour
    slots = slot_allocation(intervals)
    assert (slots["long_slots"], slots["short_slots"]) == (5, 5)
    assert slots["alignment"] == "FALLBACK"


@pytest.mark.parametrize("distance,expected", [(0, 7), (.01, 8), (4, 8), (4.01, 7), (None, 7)])
@pytest.mark.parametrize("side", ["BULLISH", "BEARISH"])
def test_ten_slot_distance(side, distance, expected):
    from app.trading import native_execution as execution
    assert execution.MAX_POSITIONS == service.MAX_OPEN_TRADES == 10
    intervals = {tf: dict(status="VALID", direction=side) for tf in ("1h", "4h", "1d")}
    intervals["1h"]["distance_percent"] = -distance if distance and side == "BEARISH" else distance
    result = slot_allocation(intervals)
    assert result["same_direction_slots"] == expected
    assert result["opposite_direction_slots"] == 10 - expected


def test_native_slot_reallocation_only_gates_new_entries(monkeypatch):
    from app.trading import native_execution as execution

    active = [
        {"symbol": symbol, "direction": "LONG", "entry_price": 100,
         "stop_loss": 90, "target_index": 0}
        for symbol in ("A", "B", "C")
    ]
    active.append({"symbol": "D", "direction": "SHORT", "entry_price": 100,
                   "stop_loss": 98, "target_index": 1})
    original = [row.copy() for row in active]

    class ActiveTrades:
        def execute(self, query):
            assert query == "SELECT * FROM v093_trades WHERE status='ACTIVE'"
            return self

        def fetchall(self):
            return active

    directions = {tf: {"status": "VALID", "direction": "BEARISH"}
                  for tf in ("1d", "4h", "1h")}
    monkeypatch.setattr(service, "btc_snapshot",
                        lambda *_: dict(slot_allocation(directions), intervals=directions))
    monkeypatch.setattr(execution, "_entry_reject", lambda db, setup, reason, *args: reason)
    monkeypatch.setattr(execution, "quote_valid", lambda *_: False)

    def try_entry(direction):
        scores = {"long_score": 70, "short_score": 60}
        if direction == "SHORT":
            scores = {"long_score": 60, "short_score": 70}
        monkeypatch.setattr(service, "get_evaluation_for_source", lambda *_: scores)
        setup = {"score": 70, "direction_score": 70, "symbol": "NEW", "direction": direction}
        return execution._activate(ActiveTrades(), setup, 100, (99, 100, END), END, 0.05)

    assert try_entry("LONG") == "DIRECTION_CAPACITY_FULL"
    assert try_entry("SHORT") == "ENTRY_QUOTE_STALE"
    assert active == original
    # Nine used slots plus a TP1-protected position still allow the tenth.
    active.extend(dict(active[0], symbol=str(i), direction="SHORT") for i in range(6))
    assert try_entry("SHORT") == "ENTRY_QUOTE_STALE"
    active.append(dict(active[-1], symbol="LAST"))
    assert try_entry("SHORT") == "MAX_POSITIONS"


def fixed_plan(plan):
    """Match structural_plan's C2 output contract, including persisted policy."""
    def build(symbol, ob, price, stamp, margin, risk, target_context=None, **kwargs):
        if target_context and target_context["engine"] == "C2":
            target_context["dynamic"] = dict(filled=0, bucket=stamp//M, barriers=[], swings=[])
        return plan, None
    return build


@pytest.mark.parametrize("engine", ["LEGACY", "C2"])
def test_main_full_lifecycle_persistence(fresh,monkeypatch,engine):
    monkeypatch.setenv("MCORE_TARGET_ENGINE", engine)
    if dynamic.enabled():
        dynamic.init()
    from app.trading.native_execution import process_native_books
    from app.trading import native_execution as execution
    pending()
    add("15m",END)
    native.confirm_hourly(END+M)
    stamp=END+M+2
    monkeypatch.setattr(service,"get_evaluation_for_source",lambda *a:{"long_score":70,"short_score":40,"long_breakdown":{}})
    monkeypatch.setattr(service,"btc_snapshot",lambda *a:{"intervals":{tf:{"status":"VALID"} for tf in ("1h","4h","1d")},"long_slots":3,"short_slots":1})
    monkeypatch.setattr(execution,"structural_plan",fixed_plan((98, [104,108,112], 5.9)))
    prev={SYMBOL:(99.4,99.5,stamp-1,stamp-1)}
    curr={SYMBOL:(100.1,100.2,stamp,stamp)}
    process_native_books(prev,{},stamp,False,.15)
    assert service.list_v093_trades()==[]
    process_native_books(curr,prev,stamp,True,.15)
    rows=service.list_v093_trades()
    assert len(rows)==1 and rows[0]["status"]=="ACTIVE"
    assert rows[0]["margin_usd"]==pytest.approx(50)
    assert rows[0]["entry_price"]==100.2
    # At the entry mark the realized and estimated exit fees are separate.
    assert rows[0]["entry_fee"] == pytest.approx(0.20)
    assert service.account_values() == pytest.approx((1000, -0.20, -0.20))
    assert rows[0]["remaining_margin_usd"]==pytest.approx(50)
    assert not rows[0]["capacity_released"]
    # Re-open persisted state with no pre-restart execution reader.
    execution._reader.db.close()
    execution._reader.path=None
    database.init_db()
    service.init_v093_schema()
    native.init_native_setup_schema()
    if engine == "C2":
        dynamic.init()
        with database.get_db() as db:
            assert dynamic.policy_for(db, rows[0]["trade_id"])["bucket"] == stamp//M
    assert service._load_trade(rows[0]["trade_id"]).remaining_quantity==rows[0]["remaining_quantity"]
    process_native_books({SYMBOL:(90,91,stamp+1,stamp+1)}, {},stamp+1,True,.15,connected=lambda:False)
    assert service.list_v093_trades()[0]["status"]=="ACTIVE"
    process_native_books(curr,prev,stamp,True,.15)
    assert len(service.list_v093_trades())==1
    for i,price in enumerate((104,108,112),1):
        q={SYMBOL:(price,price+.1,stamp+i,stamp+i)}
        process_native_books(q,{},stamp+i,True,.15)
        current=service.list_v093_trades()[0]
        assert current["remaining_margin_usd"]==pytest.approx(50/2**i if engine=="C2" else {1:25,2:12.5,3:0}[i])
        if i<3:
            assert current["capacity_released"]==1
    rows=service.list_v093_trades()
    assert len(rows)==1 and rows[0]["net_realized_pnl"]>0
    if engine=="C2":
        # A rolling plan retains a runner beyond its last known target.
        assert rows[0]["status"]=="ACTIVE"
        assert rows[0]["remaining_quantity"]==pytest.approx(rows[0]["initial_quantity"]/8)
    else:
        assert rows[0]["status"]=="TARGET HIT"
        assert rows[0]["remaining_quantity"]==0
    assert [e["event_type"] for e in rows[0]["events"] if e["event_type"].startswith("TP")]==["TP1","TP2","TP3"]
    assert setup_row()["status"]==rows[0]["status"]
    assert service.signal_score_gate(60,60)[0]
    assert not service.signal_score_gate(59.99,90)[0]


def test_native_dynamic_market_universe(fresh, monkeypatch):
    import asyncio
    from app.market import data_engine as module
    monkeypatch.delenv("MCORE_MARKETS_FILE", raising=False)
    symbols = ["BTC-SWAP-USDT"] + [f"TEST{i}-SWAP-USDT" for i in range(489)]
    async def snapshot(**kwargs):
        return {"contracts":[{"symbol":s} for s in symbols],
                "crypto_usdt_contracts":len(symbols),"priced_contracts":len(symbols)}
    monkeypatch.setattr(module,"market_snapshot",snapshot)
    async def run():
        engine=module.DataEngine()
        try:
            await engine.fetch_market(END)
            assert engine.native_risk_fraction==.25
            assert len(engine.contracts)==490
            assert engine.native_symbols==frozenset(symbols)
            assert engine.native_quote_symbols==frozenset(symbols)
            symbols.append("NEW-SWAP-USDT")
            await engine.fetch_market(END)
            assert len(engine.contracts)==491
            assert "NEW-SWAP-USDT" in engine.native_symbols
        finally:
            await engine.api.close()
    asyncio.run(run())


def test_chart_current_snapshot_uses_real_ohlc_and_bucket():
    from app.web.chart import parse_current_candle
    def raw(ts,o,h,l,c):
        return [ts,str(o),str(h),str(l),str(c),"10",ts+M-1,"1000",3]
    assert parse_current_candle([raw(END-M,99,102,98,101),raw(END,101,104,100,103)],"15m",END+1)=={"timestamp":END,"open":101,"high":104,"low":100,"close":103}
    assert parse_current_candle([raw(END-M,99,102,98,101)],"15m",END+1) is None
    assert parse_current_candle([raw(END,101,99,100,103)],"15m",END+1) is None
    assert parse_current_candle([raw(END,101,104,100,103)],"15m",END+M) is None


def test_chart_overlays_match_direction_source(fresh):
    from app.web.chart_indicators import build_overlays
    history()
    result=build_overlays(SYMBOL,END)
    expected=analyze_symbol(SYMBOL,END)
    assert result["missing"]==[]
    assert result["scores"]["long"]==expected["long"]["score"]
    assert result["scores"]["short"]==expected["short"]["score"]
    assert set(result["sma"])=={"1h","4h","1d"}
    assert set(result["rsi"])=={"1h","4h"}
    assert result["daily"]["source_timestamp"]==END-24*H
    assert len(result["profile"]["bins"])==100
    assert all(p["time"]<=END//1000 for pts in result["sma"].values() for p in pts)


@pytest.mark.parametrize("sign,levels,expected",[
    (1,[101,102,104,104.04,108,112,116],[104,108,112]),
    (-1,[99,98,96,95.96,92,88,84],[96,92,88]),
    (1,[101,104,108],[104,108]),
    (-1,[99,96],[96]),
    (1,[100.5,101,102],[]),
    (-1,[99.5,99,98],[]),
])
def test_native_target_selection_skips_low_rr(sign,levels,expected):
    from app.trading.native_execution import select_structural_targets, net_per_unit
    entry=100
    stop=entry-sign*2
    quantity=2.5
    risk=-quantity*net_per_unit(entry,stop,sign)
    assert select_structural_targets(levels,entry,sign,quantity,risk,1)==expected


@pytest.mark.parametrize("side,prices",[
    ("LONG",[104]),("LONG",[104,108]),("LONG",[104,108,112]),
    ("SHORT",[96]),("SHORT",[96,92]),("SHORT",[96,92,88]),
])
def test_native_variable_target_count_closes_all(side,prices):
    trade=Trade("variable",SYMBOL,side,100,50,LEVERAGE)
    trade.initial_stop=trade.stop=98 if side=="LONG" else 102
    trade.targets=prices
    trade.realized_pnl=-100*trade.initial_quantity*FEE_RATE
    initial=trade.initial_quantity
    for i,price in enumerate(prices,1):
        book=(price,price+.01,i,i) if side=="LONG" else (price-.01,price,i,i)
        events=execute_quote(trade,book,i)
        assert events[0]["type"]==f"TP{i}"
        if i<len(prices):
            assert trade.remaining_quantity==pytest.approx(initial*(.5 if i==1 else .25))
            assert trade.status=="ACTIVE"
        else:
            assert trade.remaining_quantity==pytest.approx(0)
            assert trade.status=="TARGET HIT"
            assert events[-1]["type"]=="TRADE_CLOSED"
    assert trade.realized_pnl>0


def test_native_structural_risk_25_percent(fresh,monkeypatch):
    from types import SimpleNamespace
    from app.trading import native_execution as e
    ob=SimpleNamespace(direction="SHORT",high=.004313,low=.004127,created_at=END)
    monkeypatch.setattr(e,"closed_source",lambda *a:[object()])
    monkeypatch.setattr(e.structure,"atr",lambda *a:.00004)
    monkeypatch.setattr(e.structure,"confirmed_pivots",lambda rows,tf:[] if tf=="15m" else [SimpleNamespace(kind="LOW",price=.0037,pivot_timestamp=END)])
    monkeypatch.setattr(e.structure,"detect_recent_bos",lambda *a:None)
    # Provide candle attributes used by the unswept-level filter.
    monkeypatch.setattr(e,"closed_source",lambda *a:[SimpleNamespace(timestamp=END,high=.0044,low=.0037)])
    assert e.structural_plan(SYMBOL,ob,.004127,END,50,.15)[0][2]==pytest.approx(7.5)
    plan,reason=e.structural_plan(SYMBOL,ob,.004127,END,50,.25)
    assert reason is None
    assert 7.5<plan[2]<=12.5
    assert e.structural_plan(SYMBOL,ob,.0040,END,50,.25)[1]=="NO_STRUCTURAL_TARGET_AT_1_5R"


@pytest.mark.parametrize("direction,long_score,short_score,allowed",[
    ("LONG",50,40,True),("SHORT",40,50,True),
    ("LONG",60,60,False),("SHORT",55,55,False),
    ("LONG",50,51,False),("SHORT",51,50,False),
    ("LONG",20,10,True),("SHORT",10,20,True),
    ("LONG",70,None,False),("SHORT",None,70,False),
    ("LONG",float("nan"),40,False),("SHORT",40,101,False),
])
def test_native_entry_direction_dominance(direction,long_score,short_score,allowed):
    from app.trading.native_execution import direction_still_dominant
    assert direction_still_dominant({"long_score":long_score,"short_score":short_score},direction) is allowed
    assert not direction_still_dominant(None,direction)


def test_native_equity_hourly_live_then_frozen(fresh,monkeypatch):
    values=[1000.,0.,1.]
    monkeypatch.setattr(service,"account_values",lambda:tuple(values))
    assert service.record_native_live_equity(END+1000)
    values[2]=3.
    assert service.record_native_live_equity(END+H-1)
    assert service.list_equity_snapshots()[-1]["equity_usd"]==1003.
    assert not service.record_native_live_equity(END+H-1)
    values[1]=2.; values[2]=4.
    assert service.record_native_live_equity(END+H)
    values[2]=5.
    assert service.record_native_live_equity(END+H+1000)
    points=service.list_equity_snapshots()
    assert [p["timestamp_ms"] for p in points]==[END,END+H]
    assert [p["equity_usd"] for p in points]==[1003.,1007.]
    assert not service.record_native_live_equity(END+100)
    assert service.list_equity_snapshots()==points


@pytest.mark.parametrize("side,entry,lo,hi,target",[
    ("SHORT",.11761,.11761,.13459,.10),
    ("LONG",100.,80.,100.,110.),
])
def test_native_wide_stop_is_capped(monkeypatch,side,entry,lo,hi,target):
    from types import SimpleNamespace
    from app.trading import native_execution as e
    ob=SimpleNamespace(direction=side,high=hi,low=lo,created_at=END)
    monkeypatch.setattr(e,"closed_source",lambda *a:[SimpleNamespace(timestamp=END,high=hi,low=lo)])
    monkeypatch.setattr(e.structure,"atr",lambda *a:entry*.01)
    monkeypatch.setattr(e.structure,"confirmed_pivots",lambda rows,tf:[] if tf=="15m" else [SimpleNamespace(kind="LOW" if side=="SHORT" else "HIGH",price=target,pivot_timestamp=END)])
    monkeypatch.setattr(e.structure,"detect_recent_bos",lambda *a:None)
    plan,reason=e.structural_plan(SYMBOL,ob,entry,END,50,.25)
    assert reason is None
    stop,targets,risk=plan
    assert risk==pytest.approx(12.5)
    assert targets==[target]
    assert -50*e.LEVERAGE/entry*e.net_per_unit(entry,stop,e.sign_of(side))<=12.5+1e-10


@pytest.mark.parametrize("side,stop,index,expected",[
    ("LONG",98,0,False),("LONG",100,1,False),("LONG",100.2,1,True),
    ("SHORT",102,0,False),("SHORT",100,1,False),("SHORT",99.8,1,True),
    ("SHORT",None,2,False),
])
def test_native_capacity_requires_secured_stop(side,stop,index,expected):
    assert service.native_capacity_released(side,100,stop,index) is expected


def test_native_pending_setup_serialization(fresh):
    pending()
    rows=service._serialize_setup_rows([setup_row()])
    assert rows[0]["status"]==native.PENDING
    assert "remaining_margin_usd" not in rows[0]


@pytest.mark.parametrize("side,stop,wick,close,breach",[
    ("LONG",99,98,99.5,98.8),
    ("SHORT",101,102,100.5,101.2),
])
def test_native_stop_waits_for_closed_15m(fresh,side,stop,wick,close,breach):
    from app.trading.native_execution import confirmed_stop_close
    t=Trade("confirm",SYMBOL,side,100,50,LEVERAGE)
    t.initial_stop=t.stop=stop
    t.targets=[110] if side=="LONG" else [90]
    t.realized_pnl=-100*t.initial_quantity*FEE_RATE
    t.stop_updates=[{"timestamp":END+1,"stop":stop}]
    book=lambda price,ts:(price,price+.01,ts,ts) if side=="LONG" else (price-.01,price,ts,ts)
    assert execute_quote(t,book(wick,END+2),END+2)==[]
    add("15m",END,close=close,high=max(102,close),low=min(98,close),op=100)
    with database.get_db() as db:
        assert confirmed_stop_close(db,t,END+1,END+M) is None
    add("15m",END+M,close=breach,high=103,low=97,op=100)
    with database.get_db() as db:
        assert confirmed_stop_close(db,t,END+1,END+2*M-1) is None
        confirmed=confirmed_stop_close(db,t,END+1,END+2*M)
    assert confirmed["confirmed_at_ms"]==END+2*M
    events=execute_quote(t,book(breach,END+2*M+1),END+2*M+1,confirmed)
    assert events[0]["type"]=="STOP_LOSS"
    assert t.status=="STOPPED OUT"
    assert events[0]["confirmation_15m"]["candle_close"]==breach

def test_native_stale_other_quote_does_not_block(fresh,monkeypatch):
    from app.trading import native_execution as e
    pending()
    add("15m",END)
    native.confirm_hourly(END+M)
    stamp=END+M+2
    monkeypatch.setattr(service,"get_evaluation_for_source",lambda *a:{"long_score":70,"short_score":20})
    monkeypatch.setattr(service,"btc_snapshot",lambda *a:{"intervals":{tf:{"status":"VALID"} for tf in ("1h","4h","1d")},"long_slots":3,"short_slots":1})
    monkeypatch.setattr(e,"structural_plan",lambda *a:((98,[104],5),None))
    # Insert another valid trade and a deliberately old executable mark.
    with database.get_db() as db:
        db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,score,score_json,created_at_ms,bos_swing_price,status)
            VALUES('other','OTHER','LONG',100,98,100,70,'{}',?,105,'ACTIVE')""",(END,))
        db.execute("""INSERT INTO v093_trades(trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,
            initial_quantity,remaining_quantity,initial_stop,stop_loss,targets_json,target_index,realized_pnl,status,opened_at_ms,stop_updates_json)
            VALUES('other','other','OTHER','LONG',100,50,5,2.5,2.5,98,98,'[104]',0,-.2,'ACTIVE',?,'[]')""",(END,))
        db.execute("""INSERT INTO market_tickers(symbol,bid,ask,last_price,event_time_ms,updated_at_ms)
            VALUES('OTHER',100,100.1,100,?,?)""",(END,END))
    e.process_native_books({SYMBOL:(100.1,100.2,stamp,stamp)},{SYMBOL:(99.4,99.5,stamp-1,stamp-1)},stamp,True,.25)
    assert setup_row()["status"]=="ACTIVE"


def test_native_performance_snapshot_is_bounded():
    from app.market.data_engine import DataEngine
    engine=DataEngine()
    try:
        samples=engine.performance_samples["book_processing_ms"]
        samples.extend(range(5000))
        r=engine.performance_snapshot()["book_processing_ms"]
        assert r["count"]==4096 and r["max"]==4999
        assert r["p50"]<=r["p95"]<=r["p99"]
    finally:
        import asyncio
        asyncio.run(engine.api.close())

def test_native_irrelevant_book_has_no_writer_lock(fresh,monkeypatch):
    from app.trading.native_execution import process_native_books
    from contextlib import contextmanager
    original=service.get_db
    statements=[]
    @contextmanager
    def observed():
        with original() as db:
            db.set_trace_callback(statements.append)
            yield db
    monkeypatch.setattr(service,"get_db",observed)
    process_native_books({"UNRELATED":(1,1.01,END,END)},{},END,True,.25)
    assert not any("BEGIN IMMEDIATE" in sql.upper() for sql in statements)


def test_native_execution_fifo(fresh,monkeypatch):
    import asyncio
    from app.market.data_engine import DataEngine
    from app.trading import native_execution
    seen=[]
    monkeypatch.setattr(native_execution,"process_native_books",lambda books,previous,now,*a,**k:seen.append(now))
    async def run():
        engine=DataEngine()
        engine.running=True
        worker=asyncio.create_task(engine.native_execution_worker())
        try:
            for i in range(5):
                await engine.execution_queue.put(({SYMBOL:(1,1.01,END+i,END+i)},{},END+i,0))
            await engine.execution_queue.put(None)
            await worker
            assert seen==list(range(END,END+5))
            assert engine.execution_queue.empty()
            assert engine.execution_errors==0
            assert engine.execution_messages==5
            assert engine.execution_batches==1
        finally:
            engine.execution_pool.shutdown(wait=True)
            await engine.api.close()
    asyncio.run(run())


def test_native_due_query_matches_original(fresh):
    from app.signals import evaluation_repository as er
    add("1h",END-H)
    add("1h",END)
    now=END+H
    assert er.get_due_evaluation_symbols([SYMBOL,SYMBOL,"UNKNOWN"],server_time=now)==[(SYMBOL,END)]
    assert er.get_due_evaluation_symbols([SYMBOL],attempted={SYMBOL:END},server_time=now)==[]


def test_native_spawned_evaluation_parity(fresh):
    from concurrent.futures import ProcessPoolExecutor
    from multiprocessing import get_context
    from app.signals import evaluation_repository as er
    history()
    source=END-H
    expected=er.compute_evaluation(SYMBOL,source)
    assert expected is not None
    with ProcessPoolExecutor(max_workers=1,mp_context=get_context("spawn")) as pool:
        actual=pool.submit(er.compute_evaluation,SYMBOL,source,str(database.DB_PATH)).result(timeout=30)
    assert actual==expected
    assert er.publish_evaluation(SYMBOL,source,actual)==er.get_evaluation_for_source(SYMBOL,source)

def test_native_publish_rejects_wrong_source():
    from app.signals import evaluation_repository as er
    with pytest.raises(ValueError):
        er.publish_evaluation(SYMBOL,END,{"symbol":SYMBOL,"source_timestamp":END-H})


@pytest.mark.parametrize("left,right",[(1,1),(3,3),(2,5),(5,2)])
def test_vectorized_swings_match_reference(left,right):
    import numpy as np
    from app.strategy.indicators import swing_points
    rng=np.random.default_rng(42)
    for n in (0,1,6,7,200,250):
        highs=rng.integers(10,30,n).astype(float)
        lows=highs-rng.integers(0,10,n)
        expected_h=np.zeros(n,dtype=bool)
        expected_l=np.zeros(n,dtype=bool)
        for j in range(left,n-right):
            hw=highs[j-left:j+right+1]
            lw=lows[j-left:j+right+1]
            expected_h[j]=highs[j]==hw.max() and np.count_nonzero(hw==highs[j])==1
            expected_l[j]=lows[j]==lw.min() and np.count_nonzero(lw==lows[j])==1
        h,l=swing_points(highs,lows,left,right)
        np.testing.assert_array_equal(h,expected_h)
        np.testing.assert_array_equal(l,expected_l)


def test_native_btc_cache_content_invalidation(fresh):
    from app.signals import market_analyzer as a
    from app.strategy.btc_bias import analyze_btc_bias
    from app.market.candle_repository import load_closed_candles
    history()
    a._btc_bias_cached.cache_clear()
    rows={tf:load_closed_candles(SYMBOL,tf,END,limit=200) for tf in ("1h","4h")}
    keys=[a._candle_key(rows[tf]) for tf in ("1h","4h")]
    expected=analyze_btc_bias(rows)["bias"]
    assert a._btc_bias_cached(*keys)==expected
    assert a._btc_bias_cached(*keys)==expected
    assert a._btc_bias_cached.cache_info().hits==1
    rows["1h"][-1].close*=.99
    changed=[a._candle_key(rows[tf]) for tf in ("1h","4h")]
    assert a._btc_bias_cached(*changed)==analyze_btc_bias(rows)["bias"]
    assert a._btc_bias_cached.cache_info().misses==2
    a._btc_bias_cached.cache_clear()


def test_closed_bundle_matches_single_reads(fresh):
    from app.market.candle_repository import load_closed_bundle,load_closed_candles
    history()
    requests=[(SYMBOL,tf) for tf in ("15m","1h","4h","1d")]+[(SYMBOL,"1h"),("UNKNOWN","1h")]
    add("1h",END)
    bundle=load_closed_bundle(requests,END,limit=80)
    for symbol,tf in requests:
        assert bundle[symbol,tf]==load_closed_candles(symbol,tf,END,limit=80)
    assert bundle[SYMBOL,"1h"][-1].timestamp==END-H

def test_native_higher_cache_parity(fresh,monkeypatch):
    from app.signals import market_analyzer as a
    history()
    a._higher_tf_cached.cache_clear()
    original=a.analyze_symbol(SYMBOL,END)
    assert a.analyze_symbol(SYMBOL,END)==original
    assert a._higher_tf_cached.cache_info().hits>=3
    monkeypatch.setattr(a,"_component",lambda kind,tf,rows:
        a.calculate_indicators(rows) if kind=="indicators" else
        a.analyze_elliott_waves(rows,tf) if kind=="elliott" else
        a.calculate_previous_day_levels(rows))
    assert a.analyze_symbol(SYMBOL,END)==original
    a._higher_tf_cached.cache_clear()

def test_native_book_coverage_distinguishes_ages():
    import asyncio
    from app.market.data_engine import DataEngine
    async def run():
        e=DataEngine()
        try:
            e.native_symbols=frozenset(("A","B","C","D","E","F"))
            now=200000
            e.book_event_times={"A":now-100,"B":now-6000,"C":now-31000,"D":now-121000,"E":now+1}
            e.execution_books={"A":(1,1.1,now-100,now-10)}
            r=e.book_coverage_snapshot(now)
            assert r["eligible"]==6
            assert all(r[k]==1 for k in ("never_seen_since_connect","venue_age_0_5s","venue_age_5_30s","venue_age_30_120s","venue_age_over_120s","future_venue_timestamp","receipt_fresh_5s"))
        finally:
            e.execution_pool.shutdown(wait=True)
            await e.api.close()
    asyncio.run(run())


def test_websocket_stop_interrupts_retry(monkeypatch):
    import asyncio
    from app.exchange import toobit_ws as mod
    async def run():
        client=mod.ToobitMarketWebSocket(lambda:[],lambda p:None)
        class Failed:
            async def __aenter__(self):
                client.stop()
                raise TimeoutError("test")
            async def __aexit__(self,*args):
                return False
        monkeypatch.setattr(mod.websockets,"connect",lambda *a,**k:Failed())
        await asyncio.wait_for(client.run_forever(),timeout=.5)
        assert not client.connected
        assert "TimeoutError" in client.last_disconnect_reason
    asyncio.run(run())


def test_display_and_fifo_generation():
    import asyncio, time
    from app.market.data_engine import DataEngine
    async def run():
        e=DataEngine()
        try:
            e.native_quote_symbols={SYMBOL}
            e._on_ws_connection(True)
            t=time.time_ns()//1000000
            await e._on_ws_message({"topic":"wholeBookTicker","data":[
                {"s":SYMBOL,"b":b,"a":b+2,"E":t+offset}
                for b,offset in [(90,-1),(100,0),(97,-2)]]})
            first,second=[e.execution_queue.get_nowait() for _ in range(2)]
            assert first[0][SYMBOL][0]==90 and second[1]==first[0]
            assert e.execution_books is e.live_prices.books
            assert e.live_prices.display_quote(SYMBOL,t+100)[:6]==(101,t,second[0][SYMBOL][3],100,102,"mid")
            e.live_prices.update({SYMBOL:(999,t,t)})
            assert e.live_prices.display_quote(SYMBOL,t+5001)[3:6]==(None,None,"last")
            assert e.live_prices.display_quote(SYMBOL,t+10001) is None
            e._on_ws_connection(False)
            assert not e.execution_books and not e.live_prices.quotes
            e._on_ws_connection(True)
            assert e.connection_generation!=first[3]
        finally:
            e.execution_pool.shutdown()
            await e.api.close()
    asyncio.run(run())


@pytest.mark.parametrize("direction,side", [("LONG",0),("SHORT",1)])
def test_stale_then_hard_loss_and_tp(direction,side):
    sign=1 if side==0 else -1
    for target in (False,True):
        t=Trade("id",SYMBOL,direction,100,50,LEVERAGE)
        t.initial_stop=t.stop=100-10*sign
        t.targets=[100+4*sign]
        t.realized_pnl=-100*t.initial_quantity*FEE_RATE
        price=100+(4 if target else -6)*sign
        book=(price-side,price+1-side,100,100)
        before=t.realized_pnl
        assert execute_quote(t,book,5101)==[] and t.realized_pnl==before
        events=execute_quote(t,book,101)
        assert events[0]["price"]==price
        assert events[0]["type"]==("TP1" if target else "HARD_LOSS_25_PERCENT_MARGIN")
        assert t.realized_pnl==pytest.approx(before+((price-100)*sign-price*FEE_RATE)*t.initial_quantity)


def test_total_book_age_includes_venue_delay():
    assert not quote_valid((1,2,1000,4000),6001)
    assert quote_valid((1,2,1000,4000),6000)


def test_startup_picks_one_socket_and_closes_others(monkeypatch):
    import asyncio
    from app.exchange.toobit_ws import ToobitMarketWebSocket
    class Socket:
        closed=False
        async def close(self):
            self.closed=True
    sockets=[Socket() for i in range(3)]
    choices=iter(zip([204,178,193],sockets))
    async def probe(family):
        return next(choices)
    async def run():
        client=ToobitMarketWebSocket(lambda:[],None)
        monkeypatch.setattr(client,"_probe",probe)
        async with client._market_socket() as chosen:
            await asyncio.sleep(0)
            assert chosen is sockets[1] and not chosen.closed
            assert sockets[0].closed and sockets[2].closed
        assert all(s.closed for s in sockets)
    asyncio.run(run())


def test_history_latest_close_first_and_commit_only(fresh,monkeypatch):
    from app.main import v093_trade_history
    notices=[]
    monkeypatch.setattr(service,"history_listener",lambda:notices.append(True))
    with service.get_db() as db:
        for i in range(28):
            key=str(i)
            db.execute("""INSERT INTO ob_setups(ob_id,symbol,direction,ob_high,ob_low,entry,score,score_json,created_at_ms,bos_swing_price,status)
                VALUES(?,?,'LONG',100,98,100,?,'{}',?,105,'ACTIVE')""",(key,key,100-i,END))
            db.execute("""INSERT INTO v093_trades(trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,
                initial_quantity,remaining_quantity,initial_stop,stop_loss,targets_json,target_index,realized_pnl,status,opened_at_ms,stop_updates_json)
                VALUES(?,?,?,'LONG',100,50,5,2.5,2.5,98,98,'[104]',0,-.2,'ACTIVE',?,'[]')""",(key,key,key,END-i))
        for i in range(27):
            trade=service._load_trade(str(i))
            trade.status="CLOSED"
            service._save_trade(trade,END+min(i,25),[{"type":"MANUAL_CLOSE"}])
        assert not notices
    assert notices==[True]
    assert [r["trade_id"] for r in v093_trade_history(1)["trades"]]==list(map(str,range(26,1,-1)))
    assert [r["trade_id"] for r in v093_trade_history(2)["trades"]]==["1","0"]
    with pytest.raises(RuntimeError):
        with service.get_db():
            trade=service._load_trade("27")
            trade.status="CLOSED"
            service._save_trade(trade,END+100,[{"type":"MANUAL_CLOSE"}])
            raise RuntimeError("abort")
    assert notices==[True] and v093_trade_history(1)["total"]==27


def arm_side(side, bars=1):
    pending()
    if side=="SHORT":
        with database.get_db() as db:
            db.execute("UPDATE ob_setups SET direction='SHORT',entry=98")
    for i in range(bars):
        add("15m",END+i*M)
    native.confirm_hourly(END+bars*M)


def cross(side,stamp,**options):
    from app.trading.native_execution import process_native_books
    bid=100.1 if side=="LONG" else 97.8
    process_native_books({SYMBOL:(bid,bid+.1,stamp,stamp)},
        {SYMBOL:(99,99.1,stamp-1,stamp-1)},stamp+options.pop("delay",0),
        options.pop("enabled",True),.25,**options)


@pytest.mark.parametrize("side",["LONG","SHORT"])
@pytest.mark.parametrize("close",[98,99,100])
def test_unlimited_retests_hourly_wicks(fresh,side,close):
    add("1h",END-H,close=110,high=111)
    add("1h",END,close=close,high=115,low=80)
    arm_side(side,7)
    assert setup_row()["touch_count"]==6
    assert setup_row()["status"]==native.PENDING
    assert setup_row()["retest_confirmed_at_ms"]==END+M


@pytest.mark.parametrize("side",["LONG","SHORT"])
@pytest.mark.parametrize("close",[97.99,100.01])
def test_outside_hour_before_confirmation_is_ignored(fresh,side,close):
    arm_side(side,0)
    add("1h",END+H,close)
    native.confirm_hourly(END+2*H-1)
    assert setup_row()["status"]==native.PENDING
    native.confirm_hourly(END+2*H)
    assert setup_row()["status"]==native.PENDING
    add("1h",END+2*H,99)
    native.init_native_setup_schema()
    native.confirm_hourly(END+3*H)
    assert setup_row()["status"]==native.PENDING


@pytest.mark.parametrize("side",["LONG","SHORT"])
@pytest.mark.parametrize("block",["MAX_POSITIONS","INVALID_RISK_PLAN","C2_PATH_BLOCKED",
    "STALE","DISABLED","EXCLUDED","MISSING_HOURLY_CANDLE","SUCCESS"])
@pytest.mark.parametrize("engine", ["LEGACY", "C2"])
def test_retry_after_retest_and_consumption_recovery(fresh,monkeypatch,side,block,engine):
    monkeypatch.setenv("MCORE_TARGET_ENGINE", engine)
    if dynamic.enabled():
        dynamic.init()
    import sqlite3
    from app.trading import native_execution as ex
    bars=4 if block=="MISSING_HOURLY_CANDLE" else 1
    arm_side(side,bars)
    stamp=END+bars*M+2
    snapshot=fresh/"earlier.db"
    with database.get_db() as db, sqlite3.connect(snapshot) as old:
        db.backup(old)
    monkeypatch.setattr(service,"get_evaluation_for_source",lambda *a:{
        "long_score":80 if side=="LONG" else 10,"short_score":80 if side=="SHORT" else 10})
    monkeypatch.setattr(service,"btc_snapshot",lambda *a:{"intervals":{"1h":{"status":"VALID"}},
        "long_slots":3,"short_slots":3})
    plan=(98,[104],5) if side=="LONG" else (100,[94],5)
    monkeypatch.setattr(ex,"MAX_POSITIONS",0 if block=="MAX_POSITIONS" else 4)
    monkeypatch.setattr(ex,"structural_plan",lambda *a:
        (None,block) if block in ("C2_PATH_BLOCKED","INVALID_RISK_PLAN") else fixed_plan(plan)(*a))
    cross(side,stamp,enabled=block!="DISABLED",delay=5001 if block=="STALE" else 0,
          eligible_symbols=set() if block=="EXCLUDED" else None)
    success=block=="SUCCESS"
    assert setup_row()["status"]==("ACTIVE" if success else native.PENDING)
    if not success:
        assert setup_row()["native_entry_reason"]=={
            "STALE":"ENTRY_EXECUTION_FILTER","DISABLED":"ENTRY_DISABLED",
            "EXCLUDED":"ENTRY_DISABLED"}.get(block,block)
    monkeypatch.setattr(ex,"MAX_POSITIONS",4)
    monkeypatch.setattr(ex,"structural_plan",fixed_plan(plan))
    native.init_native_setup_schema()
    if not success:
        assert setup_row()["status"]==native.PENDING
        # A duplicate quote pair, continued outside trading, and a leap over
        # the entire zone are not a fresh retest.
        cross(side,stamp)
        outside=101 if side=="LONG" else 97
        for before in (outside,198-outside):
            ex.process_native_books({SYMBOL:(outside,outside,stamp+4,stamp+4)},
                {SYMBOL:(before,before,stamp+3,stamp+3)},stamp+4,True,.25)
        assert not service.list_v093_trades()
        if block=="MISSING_HOURLY_CANDLE":
            add("1h",END)
        cross(side,stamp+6,enabled=False)
        assert setup_row()["status"]==native.PENDING
    cross(side,stamp+10)
    assert len(service.list_v093_trades())==1
    price=105 if side=="LONG" else 93
    ex.process_native_books({SYMBOL:(price,price,stamp+11,stamp+11)}, {},stamp+11,True,.25)
    trade=service.list_v093_trades()[0]
    if engine=="C2":
        assert trade["status"]=="ACTIVE" and trade["target_index"]==1
        assert trade["remaining_quantity"]==pytest.approx(trade["initial_quantity"]/2)
        assert trade["capacity_released"]
    else:
        assert trade["status"]=="TARGET HIT"
    native.init_native_setup_schema()
    cross(side,stamp+14)
    assert len(service.list_v093_trades())==1
    # Restore a snapshot taken before the first crossing, preserving the journal.
    with sqlite3.connect(snapshot) as old, database.get_db() as db:
        old.backup(db)
    native.init_native_setup_schema()
    assert setup_row()["status"]=="EXPIRED"
    cross(side,stamp+20)
    assert not service.list_v093_trades()


@pytest.mark.parametrize("side",["LONG","SHORT"])
def test_hourly_close_wins_race_against_quote(fresh,side):
    arm_side(side,4)
    add("1h",END,101,op=99.5)
    cross(side,END+H+2)
    assert setup_row()["status"]=="INVALIDATED"
    assert not service.list_v093_trades()


def test_expired_id_survives_cleanup_and_new_bos(fresh,monkeypatch):
    history()
    pending()
    service.expire_unactivated_setups(END+native.TTL+H)
    monkeypatch.setattr(service,"get_evaluation_for_source",lambda *a:{"long_score":70})
    monkeypatch.setattr(native,"build_hourly_ob",lambda *a,**k:
        OrderBlock("ob",SYMBOL,"LONG",100,98,END,105,70,{}))
    assert native.scan_hourly([SYMBOL],END,END-1)==0
    with database.get_db() as db:
        assert not db.execute("SELECT 1 FROM ob_setups").fetchone()


def test_reconcile_previous_rejection_without_reason_column(fresh):
    arm_side("SHORT")
    service._record_setup_event("ob","ENTRY_REJECTED",END+M+1,{"reason":"MAX_POSITIONS"})
    native.init_native_setup_schema()
    assert setup_row()["status"]==native.PENDING


def test_reconnect_cannot_replay_crossing(fresh):
    arm_side("LONG")
    cross("LONG",END+M+2,connected=lambda:False)
    assert setup_row()["native_entry_reason"]=="CONNECTION_CHANGED"
    assert setup_row()["status"]==native.PENDING


def test_failed_transaction_does_not_consume(fresh,monkeypatch):
    from app.trading import native_execution as ex
    arm_side("LONG")
    def crash(*args,**kwargs):
        raise RuntimeError("interrupted")
    monkeypatch.setattr(ex,"_activate",crash)
    with pytest.raises(RuntimeError,match="interrupted"):
        cross("LONG",END+M+2)
    native.init_native_setup_schema()
    assert setup_row()["status"]==native.PENDING
    with database.get_db() as db:
        assert not db.execute("SELECT 1 FROM native_retired_ob").fetchone()
    # No claim should survive a rolled-back admission.
    assert not service.list_v093_trades()


@pytest.mark.parametrize("side",["LONG","SHORT"])
def test_hybrid_atomic_update_and_quote_watermark(fresh,monkeypatch,side):
    # Migration starts with a pre-C2 position that has already hit TP1.
    monkeypatch.setenv("MCORE_TARGET_ENGINE","LEGACY")
    from app.trading import hybrid_migration as m, native_execution as ex
    from app.trading.target_audit import read_plan
    from app.trading import lab
    arm_side(side)
    sign=ex.sign_of(side)
    monkeypatch.setattr(service,"get_evaluation_for_source",lambda *a:{
        "long_score":80 if sign==1 else 10,"short_score":80 if sign==-1 else 10})
    monkeypatch.setattr(service,"btc_snapshot",lambda *a:{"intervals":{"1h":{"status":"VALID"}},
        "long_slots":3,"short_slots":3})
    plan=(98,[104,111,118],5) if sign==1 else (100,[94,87,80],5)
    monkeypatch.setattr(ex,"structural_plan",lambda *a:(plan,None))
    stamp=END+M+2
    cross(side,stamp)
    def tick(p,t):
        ex.process_native_books({SYMBOL:(p,p,t,t)}, {},t,True,.25)
    first=plan[1][0]
    tick(first,stamp+1)
    now=stamp+10
    with database.get_db() as db:
        rows=m.active(db)
        key=next(iter(rows))
        before=rows[key]
        assert before["target_index"]==1
        assert before["remaining_quantity"]==pytest.approx(before["initial_quantity"]*.5)
        prices=[first,first+sign*3,first+sign*6]
        quotes={key:dict(current_price=first,current_price_source="bid" if sign==1 else "ask",
                         current_price_timestamp=now-1)}
        data=dict(trade_id=key,targets=prices,old_targets=plan[1],as_of=now,executable=first,
                  target_details=[dict(method=x) for x in ("LEGACY","PROJECTED","VOLATILITY")])
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(m.Retry):
            m.apply(db,rows,{key:data},{key:{**quotes[key],"current_price":prices[1]}},now)
        assert m.active(db)==rows
        m.apply(db,rows,{key:data},quotes,now)
        assert read_plan(db,before)["target_methods"]==["LEGACY","PROJECTED","VOLATILITY"]
        assert lab.report(db,{})["plans"][0]["target_methods"]==["LEGACY","PROJECTED","VOLATILITY"]
        assert m.active(db)[key]=={**before,"targets_json":m.json.dumps(prices)}
    tick(prices[1],now)
    assert service._load_trade(key).target_index==1
    tick(prices[1],now+1)
    tick(prices[1],now+2)
    trade=service._load_trade(key)
    assert trade.target_index==2 and trade.remaining_quantity==pytest.approx(trade.initial_quantity*.25)
    tick(prices[2],now+3)
    with database.get_db() as db:
        assert [x[0] for x in db.execute("select event_type from v093_trade_events where event_type like 'TP%' order by id")]==["TP1","TP2","TP3"]


@pytest.mark.parametrize("side",["LONG","SHORT"])
@pytest.mark.parametrize("op,close,invalid",[
    (99,101,False),(99,101.001,True),(99,100.99,False),
    (99,97,False),(99,96.999,True),(99,97.01,False),
    (102,101,True),(96,97,True),(101,101,False),(97,97,False),
    (102,100,False),(96,98,False),(99,99.5,False)])
def test_hourly_body_after_confirmation(fresh,side,op,close,invalid):
    arm_side(side)
    add("1h",END,close,high=200,low=1,op=op)
    native.confirm_hourly(END+H-1)
    assert setup_row()["status"]==native.PENDING
    native.confirm_hourly(END+H)
    native.init_native_setup_schema()
    assert setup_row()["status"]==("INVALIDATED" if invalid else native.PENDING)


def test_decimal_half_is_not_a_majority():
    assert not native.outside_majority(.13,.15,.12,.14)
    assert native.outside_majority(.13,.15001,.12,.14)


@pytest.mark.parametrize("side",["LONG","SHORT"])
def test_confirmation_boundary_and_late_hour_recovery(fresh,side):
    arm_side(side,0)
    for i in range(3):
        add("15m",END+i*M,close=101)
    add("15m",END+3*M,close=99)
    add("1h",END,103,high=105)
    native.confirm_hourly(END+H)
    assert setup_row()["retest_confirmed_at_ms"]==END+H
    assert setup_row()["touch_count"]==0 and setup_row()["status"]==native.PENDING
    add("1h",END+2*H,96,low=95)
    native.confirm_hourly(END+3*H)
    assert setup_row()["status"]=="INVALIDATED"


def test_confirmation_and_invalidation_catch_up_in_one_pass(fresh):
    pending()
    add("15m",END)
    add("1h",END,102,high=105)
    native.confirm_hourly(END+H)
    assert setup_row()["status"]=="INVALIDATED"


def test_consumption_rolls_back_with_outer_transaction(fresh):
    from app.trading.native_retirement import retire
    arm_side("LONG")
    with pytest.raises(RuntimeError):
        with service.get_db() as db:
            db.execute("BEGIN IMMEDIATE")
            assert retire(db,["ob"])
            raise RuntimeError("interrupted before commit")
    native.init_native_setup_schema()
    assert setup_row()["status"]==native.PENDING


def test_native_last_price_never_triggers_legacy_fallback(fresh, monkeypatch):
    import asyncio
    from app.market.data_engine import DataEngine

    def unexpected(*args):
        pytest.fail("Native last-price update invoked legacy execution")

    monkeypatch.setattr(service, "process_fallback_quotes", unexpected)
    monkeypatch.setattr(service, "process_entry_ticks", unexpected)

    async def run():
        engine = DataEngine()
        try:
            engine.native_quote_symbols = {SYMBOL}
            for stamp, price in [(1, 100), (2, 95)]:
                await engine._on_ws_message({"topic": "wholeRealTime", "data": {
                    "s": SYMBOL, "c": price, "E": stamp}})
            assert engine.pending_prices[SYMBOL][1:3] == (95, 2)
            assert engine.execution_queue.empty()
        finally:
            await engine.close()

    asyncio.run(run())


def test_native_priority_precedes_bulk_without_5m_rollover(fresh, monkeypatch):
    import asyncio
    import time
    from app.market.data_engine import DataEngine

    async def run():
        engine = DataEngine()
        calls = []

        async def server_time():
            return {"serverTime": END}

        async def priority(stamp):
            calls.append(("priority", stamp))

        async def bulk(stamp):
            calls.append(("bulk", stamp))

        async def rollover(stamp):
            pytest.fail("Native cycle entered legacy 5m rollover")

        try:
            engine.contracts = [{"symbol": SYMBOL}]
            engine.last_market_refresh = time.monotonic()
            engine.last_priority_check = time.monotonic() - 2
            monkeypatch.setattr(engine.api, "server_time", server_time)
            monkeypatch.setattr(engine, "native_priority_15m", priority)
            monkeypatch.setattr(engine, "native_bulk_cycle", bulk)
            monkeypatch.setattr(engine, "prepare_live_rollover", rollover)
            await engine.run_cycle()
            await engine.bulk_task
            assert calls == [("priority", END), ("bulk", END)]
        finally:
            await engine.close()

    asyncio.run(run())


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_quiet_retest_requires_fresh_receipt_and_fresh_exit(fresh, side):
    arm_side(side)
    setup = setup_row()
    t = END + M + 1
    prior = (99, 99.1, t, t + 170)
    price = 100.1 if side == "LONG" else 97.8
    now = t + 49000
    book = (price, price + .1, now - 170, now)
    assert entry_quote(setup, prior, book, now) == book[1 if side == "LONG" else 0]
    assert entry_quote(setup, None, book, now) is None
    assert entry_quote(setup, prior, book, now + 4831) is None
    for received in (t - 1, t + 5001):
        assert entry_quote(setup, (99, 99.1, t, received), book, now) is None
    assert entry_quote(dict(setup, native_entry_reason_at_ms=t), prior, book, now) is None
    assert entry_quote(dict(setup, native_confirmation_cursor_ms=END-M), prior, book, now) is None
    assert entry_quote(dict(setup, expires_at_ms=now), prior, book, now) is None


@pytest.mark.parametrize("cause", ["CURRENT_QUOTE_INVALID", "PREVIOUS_QUOTE_INVALID", "CONFIRMATION_CURSOR"])
def test_entry_filter_records_exact_cause(fresh, cause):
    import json
    from app.trading.native_execution import process_native_books
    arm_side("LONG")
    t = END + M + 1
    stamp = t + (M if cause == "CONFIRMATION_CURSOR" else 49000)
    prior = (99, 99.1, t, t + (5001 if cause == "PREVIOUS_QUOTE_INVALID" else 100))
    now = stamp + (5001 if cause == "CURRENT_QUOTE_INVALID" else 100)
    process_native_books({SYMBOL: (100.1,100.2,stamp,stamp)}, {SYMBOL: prior}, now, True, .15)
    with database.get_db() as db:
        details = json.loads(db.execute("SELECT details_json FROM v093_setup_events WHERE event_type='ENTRY_REJECTED'").fetchone()[0])
    assert details["filter"] == cause
    assert details["previous_age_ms"] == now - t
    assert setup_row()["status"] == native.PENDING
    assert not service.list_v093_trades()


@pytest.mark.parametrize("side",["LONG","SHORT"])
def test_dynamic_migration_restart_and_ledger(fresh,monkeypatch,side):
    # Migration starts with a pre-C2 position that has already hit TP1.
    monkeypatch.setenv("MCORE_TARGET_ENGINE","LEGACY")
    from app.trading import dynamic as d, native_execution as ex
    from app.trading.target_audit import read_plan
    import json
    arm_side(side)
    sign=ex.sign_of(side)
    monkeypatch.setattr(service,"get_evaluation_for_source",lambda *a:{
        "long_score":80 if sign==1 else 10,"short_score":80 if sign==-1 else 10})
    monkeypatch.setattr(service,"btc_snapshot",lambda *a:{"intervals":{"1h":{"status":"VALID"}},
        "long_slots":3,"short_slots":3})
    first=104 if sign==1 else 94
    plan=(98 if sign==1 else 100,[first,first+sign*7,first+sign*14],5)
    monkeypatch.setattr(ex,"structural_plan",lambda *a:(plan,None))
    stamp=END+M+2
    cross(side,stamp)
    def tick(p,t):
        ex.process_native_books({SYMBOL:(p,p,t,t)}, {},t,True,.25)
    tick(first,stamp+1)
    monkeypatch.setenv("MCORE_TARGET_ENGINE","C2")
    d.init()
    now=stamp+10
    prices=[first+sign*i*3 for i in range(4)]
    with service.get_db() as db:
        row=next(iter(d.migration.active(db).values()))
        assert row["target_index"]==1
        key=row["trade_id"]
    tick(prices[-1],now-1)
    data=dict(trade_id=key,targets=prices,target_details=[dict(method="VOLATILITY")]*4)
    policy=dict(filled=1,bucket=now//M,barriers=[first+sign*4],swings=[])
    with service.get_db() as db:
        assert not d.publish(db,row,None,data,policy,now,(prices[1],prices[1],now,now))
    with service.get_db() as db:
        assert d.publish(db,row,None,data,policy,now,(first,first,now,now))
        assert d.migration.active(db)[key]=={**row,"targets_json":json.dumps(prices)}
    d.init()
    with service.get_db() as db:
        assert d.policy_for(db,key)==policy
        assert len(read_plan(db,row | {"targets_json":json.dumps(prices)})["target_methods"])==4
        assert not d.publish(db,row,None,data,policy,now,(first,first,now,now))
    tick(prices[1],now)
    assert service._load_trade(key).target_index==1
    tick(prices[1],now+1)
    t=service._load_trade(key)
    assert t.remaining_quantity==pytest.approx(row["remaining_quantity"]*.25)
    assert t.stop==row["stop_loss"]
    tick(prices[-1],now+2)
    assert service._load_trade(key).target_index==4
    assert service._load_trade(key).status=="ACTIVE"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
@pytest.mark.parametrize("score,reason", [
    (59.99, "ENTRY_DIR_BELOW_60"), (60, None), (80, None), (80.01, "ENTRY_DIR_ABOVE_80")
])
def test_entry_dir_range_independent_of_setup(fresh, monkeypatch, side, score, reason):
    from app.trading import native_execution as ex
    arm_side(side)
    with database.get_db() as db:
        db.execute("UPDATE ob_setups SET direction_score=91")
    monkeypatch.setattr(service, "get_evaluation_for_source", lambda *a: {
        "long_score": score if side == "LONG" else 10,
        "short_score": score if side == "SHORT" else 10})
    monkeypatch.setattr(service, "btc_snapshot", lambda *a: {
        "intervals":{"1h":{"status":"VALID"}}, "long_slots":3, "short_slots":3})
    plan = (98,[104],5) if side == "LONG" else (100,[94],5)
    monkeypatch.setattr(ex, "structural_plan", lambda *a: (plan, None))
    cross(side, END+M+2)
    row = setup_row()
    assert row["direction_score"] == 91
    if reason:
        assert row["status"] == native.PENDING and row["native_entry_reason"] == reason
    else:
        assert row["status"] == "ACTIVE"
        with database.get_db() as db:
            assert db.execute("SELECT direction_score FROM v093_trades").fetchone()[0] == score


@pytest.mark.parametrize("direction,target,stop,bid,ask,rounded_stop", [
    ("LONG", 101.076, 99.037, 101.05, 101.10, 99.0),
    ("SHORT", 98.924, 101.013, 98.90, 98.95, 101.05),
])
def test_native_exit_grid_applies_to_book_trigger_and_stop(fresh, direction, target, stop, bid, ask, rounded_stop):
    from app.trading.native_execution import _tighten, confirmed_stop_close

    trade = Trade("grid", SYMBOL, direction, 100, 50, LEVERAGE)
    trade.price_tick = "0.05"
    trade.stop = 97 if direction == "LONG" else 103
    trade.targets = [target]
    assert _tighten(trade, stop, END, "test")["stop"] == rounded_stop
    candle_close = rounded_stop - 0.05 if direction == "LONG" else rounded_stop + 0.05
    add("15m", END, close=rounded_stop)
    with database.get_db() as db:
        assert confirmed_stop_close(db,trade,END,END+M) is None
    add("15m", END+M, close=candle_close)
    with database.get_db() as db:
        assert confirmed_stop_close(db,trade,END,END+2*M)["stop"] == rounded_stop
    events = execute_quote(trade,(bid,ask,END+1,END+1),END+1)
    assert events[0]["type"] == "TP1"
    assert events[0]["price"] == (bid if direction == "LONG" else ask)


@pytest.mark.parametrize("direction,first,second,initial,expected", [
    ("LONG", 104, 110, 98, 100.20),
    ("SHORT", 96, 90, 102, 99.80),
])
def test_tp1_grid_break_even_releases_capacity(direction,first,second,initial,expected):
    trade=Trade("grid-be",SYMBOL,direction,100,50,LEVERAGE)
    trade.price_tick="0.05"
    trade.stop=initial
    trade.targets=[first,second]
    events=execute_quote(trade,(first,first,END,END),END)
    assert events[0]["type"]=="TP1"
    assert trade.stop==pytest.approx(expected)
    assert service.native_capacity_released(direction,trade.entry,trade.stop,trade.target_index)
    assert trade.status=="ACTIVE"


@pytest.mark.parametrize("direction,old,mark,expected", [
    ("LONG",100.15,103,100.20),
    ("SHORT",99.85,97,99.80),
])
def test_existing_tp1_grid_break_even_repair(direction,old,mark,expected):
    trade=Trade("grid-repair",SYMBOL,direction,100,50,LEVERAGE)
    trade.price_tick="0.05"
    trade.stop=old
    trade.targets=[mark,mark+(10 if direction=="LONG" else -10)]
    trade.target_index=1
    trade.remaining_quantity=trade.initial_quantity*.5
    assert not service.native_capacity_released(direction,trade.entry,trade.stop,1)
    events=execute_quote(trade,(mark,mark,END,END),END)
    assert [e["type"] for e in events]==["STOP_UPDATED"]
    assert trade.stop==pytest.approx(expected)
    assert service.native_capacity_released(direction,trade.entry,trade.stop,1)
    assert execute_quote(trade,(mark,mark,END+1,END+1),END+1)==[]

@pytest.fixture(autouse=True)
def neutral_market_for_legacy_scenarios(monkeypatch,request):
    # Older unit fixtures only have a single BTC candle, no cross-market feed.
    if not request.node.name.startswith("test_breadth_"):
        from app.trading import breadth
        monkeypatch.setattr(breadth,"snapshot",lambda db,stamp:dict(ready=True,blocked=[]))


@pytest.mark.parametrize('side',['LONG','SHORT'])
@pytest.mark.parametrize('votes',[0,6,7,10])
def test_breadth_entry(fresh,monkeypatch,side,votes):
    from app.trading import native_execution as ex
    from app.trading.breadth import snapshot
    arm_side(side)
    monkeypatch.setattr(service,'get_evaluation_for_source',lambda *a:{
        'long_score':70 if side=='LONG' else 10,'short_score':70 if side=='SHORT' else 10})
    monkeypatch.setattr(service,'btc_snapshot',lambda *a:{
        'intervals':{'1h':{'status':'VALID'}},'long_slots':3,'short_slots':3})
    plan=(98,[104],5) if side=='LONG' else (100,[94],5)
    monkeypatch.setattr(ex,'structural_plan',lambda *a:(plan,None))
    with database.get_db() as db:
        assert not snapshot(db,END+M)['ready']
        for i in range(20):
            close=101 if (i<votes)==(side=='LONG') else 99
            for j in range(-3,2):
                db.execute("INSERT INTO candles VALUES(?, '15m',?,100,110,90,?,1,1,1)",
                           ('X'+str(i),END+j*M,close if j<=0 else 200-close))
        assert snapshot(db,END+M)[side]==[votes*5]*2
    cross(side,END+M+2)
    row=setup_row()
    if votes<7:
        assert row['native_entry_reason']=='MARKET_BREADTH_35' and row['status']==native.PENDING
    else:
        assert row['status']=='ACTIVE'


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_c2_real_plan_restart_and_partial(fresh, monkeypatch, side):
    """Use actual candle selection, plan generation, persistence and book execution."""
    from app.trading import native_execution as ex
    monkeypatch.setenv("MCORE_TARGET_ENGINE", "C2")
    dynamic.init()
    history()
    if side == "SHORT":
        # Mirror the upward series around the OB midpoint for a bearish setup.
        with database.get_db() as db:
            db.execute("UPDATE candles SET open=198-open, close=198-close, high=198-low, low=198-high WHERE symbol=?", (SYMBOL,))
    arm_side(side)
    long = side == "LONG"
    monkeypatch.setattr(service, "get_evaluation_for_source", lambda *a: {
        "long_score": 70 if long else 10, "short_score": 10 if long else 70})
    monkeypatch.setattr(service, "btc_snapshot", lambda *a: {
        "intervals": {"1h": {"status": "VALID"}}, "long_slots": 5, "short_slots": 5})
    stamp = END + M + 2
    cross(side, stamp)
    row = setup_row()
    assert row["status"] == "ACTIVE", row["native_entry_reason"]
    key = row["trade_id"]
    trade = service._load_trade(key)
    dynamic.init()
    with database.get_db() as db:
        policy = dynamic.policy_for(db, key)
        assert policy["bucket"] == stamp // M
    target = trade.targets[0]
    fraction = dynamic.partial(trade.targets, 0, ex.sign_of(side), policy["barriers"])
    ex.process_native_books({SYMBOL: (target, target, stamp+1, stamp+1)}, {}, stamp+1, True, .25)
    after = service._load_trade(key)
    assert after.target_index == 1 and after.status == "ACTIVE"
    assert after.remaining_quantity == pytest.approx(trade.initial_quantity * (1-fraction))
    assert service.native_capacity_released(side, after.entry, after.stop, after.target_index)
