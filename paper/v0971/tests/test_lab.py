import json
import pytest
import httpx
import asyncio
from app.core import database
from app.trading import lab, v093_service
from app.trading.native_execution import execute_quote, FEE_RATE
from app.strategy.ob_hybrid import Trade


@pytest.mark.parametrize("side,book,price", [("LONG",(104,105,1,1),104),("SHORT",(95,96,1,1),96)])
def test_net_marks(side,book,price):
    t = Trade("id","X",side,100,50,5)
    t.stop = 98 if side=="LONG" else 102
    t.targets = [104,108,112] if side=="LONG" else [96,92,88]
    t.realized_pnl = -100*t.initial_quantity*FEE_RATE
    marks = []
    execute_quote(t,book,6001,observations=marks)
    assert not marks
    execute_quote(t,book,1,observations=marks)
    assert marks[0][2] == pytest.approx((4-(100+price)*FEE_RATE)*t.initial_quantity)
    assert t.remaining_quantity == pytest.approx(t.initial_quantity/2)
    realized = t.realized_pnl
    execute_quote(t,(100,100,2,2),2,observations=marks)
    assert marks[-1][2] == pytest.approx(realized-100*t.remaining_quantity*FEE_RATE)


def test_restart(tmp_path,monkeypatch):
    monkeypatch.setattr(database,"DB_PATH",tmp_path/"test.db")
    for batch in [[("a",1,-1,True),("a",2,3)], [("a",2,9),("a",3,-2)]]:
        lab.start()
        lab.publish(batch)
        lab.stop()
    assert lab.read(lab.snapshot())["a"] == dict(first=1,last=3,n=3,high=3,low=-2,opening=False)


def test_api(tmp_path,monkeypatch):
    from app.main import app
    monkeypatch.setattr(database,"DB_PATH",tmp_path/"test.db")
    database.init_db()
    v093_service.init_v093_schema()
    with database.get_db() as db:
        for i in range(3):
            db.execute("""INSERT INTO v093_trades(trade_id,ob_id,symbol,direction,entry_price,
            margin_usd,initial_quantity,remaining_quantity,realized_pnl,status,opened_at_ms,
            closed_at_ms,entry_ob_score,direction_score) VALUES(?,?,'X','LONG',100,50,1,0,?,
            'STOPPED OUT',1,60001,60,?)""",(str(i),str(i),[3,-1,9][i],65 if i<2 else None))
            for _ in range(2):
                db.execute("INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json) VALUES(?,'TRADE_ACTIVATED',1,?)",
                    (str(i),json.dumps(dict(trade_id=str(i),target_engine="C2",lab_revision="A",
                    target_details=[dict(method="PROJECTED")]) if i<2 else {})))
        for _ in range(2):
            db.execute("INSERT INTO v093_trade_events(trade_id,event_type,timestamp_ms) VALUES('0','TP1',3)")
            for stamp in (1,2):
                db.execute("""INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json)
                    VALUES('b','ENTRY_REJECTED',?,'{"reason":"CAP"}')""",(stamp,))
        db.execute("INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms) VALUES('b','OB_INVALIDATED',3)")
    async def get():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            response = await client.get("/api/lab")
            assert response.status_code == 200
            return response.json()
    d = asyncio.run(get())
    assert d["closed"] == 3
    assert ["A / C2","Combined","120–<130",2,50,2,1] in d["score"]
    assert ["A / C2","PROJECTED",2,50,2,50,1] in d["target"]
    assert any(r[2]=="Unknown" for r in d["score"])
    assert all(r[1]=="Missing" and r[-1] is None for r in d["exit"])
    assert d["setups"] == 1 and ["Temporary","CAP",2,1,1] in d["missed"]
    assert ["Terminal","OB_INVALIDATED",1,1,1] in d["missed"]
