"""Run in native mode with the existing DB schema and market repository."""
import math
import pytest
from app.strategy.native_mode import NATIVE
from app.core import database
from app.trading import v093_service as service
from app.trading import native_setups as native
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
    assert setup_row()["touch_count"]==1

def test_confirmation_gap_blocks_and_opposite_close_invalidates(fresh):
    pending()
    add("15m",END+M)
    assert native.confirm_hourly(END+2*M)==0
    assert setup_row()["retest_confirmed_at_ms"] is None
    add("15m",END,close=97.5)
    native.confirm_hourly(END+2*M)
    assert setup_row()["status"]=="INVALIDATED"

def test_setup_expiry(fresh):
    pending()
    native.confirm_hourly(END+native.TTL)
    assert setup_row()["status"]=="EXPIRED"

def test_empty_hourly_input():
    assert build_hourly_ob(SYMBOL,candles_1h=[],candles_15m=[],candles_4h=[]) is None
