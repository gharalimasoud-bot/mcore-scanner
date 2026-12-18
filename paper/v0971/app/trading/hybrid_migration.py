"""One-time native paper target migration. Preview never writes to the ledger."""
import json
from decimal import Decimal
import time
from math import isclose, isfinite
from app.trading import smart_targets as engine, native_execution as ex
from app.trading.native_setups import closed_source, HOUR, M15
from app.market.candle_repository import load_closed_candles
from app.signals.evaluation_repository import compute_evaluation

EVENT="HYBRID_TARGETS_UPDATED"


def original(db,row):
    for (raw,) in db.execute("""SELECT details_json FROM v093_setup_events
            WHERE ob_id=? AND event_type='TRADE_ACTIVATED' ORDER BY id""",(row["ob_id"],)):
        data=json.loads(raw)
        if data.get("trade_id")==row["trade_id"]:
            return data
    raise ValueError("Missing original activation for "+row["symbol"])


def plan(row,activation,now,mark=None,selector=engine.choose_adaptive_targets):
    symbol=row["symbol"]
    sign=ex.sign_of(row["direction"])
    entry=row["entry_price"]
    quantity=row["initial_quantity"]
    risk=activation["initial_risk"]
    if not isclose(risk,-quantity*ex.net_per_unit(entry,row["initial_stop"],sign),rel_tol=1e-9):
        raise ValueError("Initial risk mismatch "+symbol)
    ev=compute_evaluation(symbol,now//HOUR*HOUR-HOUR)
    m15,h1,h4=[closed_source(symbol,tf,now,size) for tf,size in
               (("15m",M15),("1h",HOUR),("4h",4*HOUR))]
    daily=load_closed_candles(symbol,"1d",now,limit=30)
    if not all((m15,h1,h4,daily,ev)):
        raise ValueError("Missing closed history "+symbol)
    gap=sign*(ev["long_score"]-ev["short_score"])
    old=json.loads(row["targets_json"]) if mark is not None else activation["targets"]
    index=row["target_index"] if mark is not None else 0
    details=activation.get("target_details") or []
    methods=[details[i].get("method","STRUCTURAL") if i<len(details)
             else activation.get("target_method") or "LEGACY" for i in range(len(old))]
    locked=[dict(price=p,method=methods[i],target=i+1,executed=True) for i,p in enumerate(old[:index])]
    diagnostics=[]
    kw={}
    if mark is not None:
        # Use the finest observed OHLC decimal place when the quote binds.
        # Avoid a sub-tick ULP that displays as an already reached price.
        digits=min(Decimal(str(v)).normalize().as_tuple().exponent for c in m15
                   for v in (c.open,c.high,c.low,c.close))
        next_price=float(Decimal(str(mark))+sign*Decimal(1).scaleb(digits))
        kw=dict(locked=locked,executable=mark,quote_floor=next_price)
    prices,chosen,reason=selector(m15,h1,h4,daily,ev["target_profile"],entry,sign,
                                 quantity,risk,gap,now,diagnostics=diagnostics,**kw)
    return dict(trade_id=row["trade_id"],symbol=symbol,as_of=now,entry=entry,
                initial_risk=risk,executable=mark,quote_floor=kw.get("quote_floor"),target_index=index,old_targets=old,
                old_methods=methods,targets=prices,target_details=chosen,target_rejections=diagnostics,
                reason=reason,atr=engine.st.atr(h1),gap=gap,
                last_closed_ms={tf:rows[-1].timestamp+engine.TF[tf] for tf,rows in
                                (("15m",m15),("1h",h1),("4h",h4),("1d",daily))})


def active(db):
    return {r["trade_id"]:dict(r) for r in db.execute(
        "SELECT * FROM v093_trades WHERE status='ACTIVE' ORDER BY trade_id")}


def check_quote(row,quotes,now):
    q=quotes.get(row["trade_id"])
    sign=ex.sign_of(row["direction"])
    if (not q or q["current_price_source"]!=("bid" if sign==1 else "ask")
            or not 0<=now-q["current_price_timestamp"]<5000
            or not isfinite(q["current_price"]) or q["current_price"]<=0):
        raise Retry("No fresh executable quote for "+row["symbol"])
    mark=q["current_price"]
    old=json.loads(row["targets_json"])
    if len(old)>row["target_index"] and sign*(mark-old[row["target_index"]])>=0:
        raise Retry("Existing exit pending for "+row["symbol"])
    return mark


class Retry(RuntimeError):
    pass


def prepare(db,quotes,now):
    rows=active(db)
    plans={}
    for key,row in rows.items():
        mark=check_quote(row,quotes,now)
        data=plan(row,original(db,row),now,mark)
        idx=row["target_index"]
        old=data["old_targets"]
        if len(data["targets"])==idx:
            # No eligible replacement. Do not silently disable existing profit exits.
            data["retained_plan"]=True
            data["targets"]=old
            data["target_details"]=[dict(price=p,method=data["old_methods"][i],target=i+1,
                executed=i<idx) for i,p in enumerate(old)]
        changes=[]
        for i in range(max(len(old),len(data["targets"]))):
            prior=old[i] if i<len(old) else None
            new=data["targets"][i] if i<len(data["targets"]) else None
            method=data["target_details"][i]["method"] if new is not None else None
            previous=data["old_methods"][i] if prior is not None else None
            reason=("EXECUTED_LOCKED" if i<idx else "NO_VALID_REPLACEMENT_KEEP_EXISTING"
                    if data.get("retained_plan") else "NO_VALID_SLOT" if new is None else
                    "UNCHANGED_VALID" if new==prior and previous==method else
                    "HYBRID_PRIORITY_"+method)
            changes.append(dict(target=i+1,old=prior,new=new,old_method=previous,method=method,reason=reason))
        data["changes"]=changes
        plans[key]=data
    return rows,plans


def apply(db,rows,plans,quotes,now):
    """Caller owns the write transaction. No trade events, fills or P&L writes."""
    if not db.in_transaction or rows!=active(db) or set(plans)!=set(rows):
        raise Retry("Active positions changed")
    if db.execute("SELECT 1 FROM trading_meta WHERE key='hybrid_migration_v1'").fetchone():
        raise ValueError("Already migrated")
    for key,row in rows.items():
        data=plans[key]
        mark=check_quote(row,quotes,now)
        idx=row["target_index"]
        old=json.loads(row["targets_json"])
        prices=data["targets"]
        sign=ex.sign_of(row["direction"])
        if (data["trade_id"]!=key or prices[:idx]!=old[:idx] or not idx<len(prices)<=3
                or data["old_targets"]!=old or data["as_of"]//M15!=now//M15
                or any(not isfinite(p) or p<=0 or sign*(p-mark)<=0 for p in prices[idx:])
                or mark!=data["executable"]):
            raise Retry("Target or quote changed for "+row["symbol"])
        data["preserved"]={field:row[field] for field in ("entry_price","initial_stop","stop_loss",
            "initial_quantity","remaining_quantity","realized_pnl","leverage","margin_usd","target_index","exit_fees")}
        data["quote_ms"]=quotes[key]["current_price_timestamp"]
        data["effective_after_ms"]=now
        encoded=json.dumps(prices,allow_nan=False)
        db.execute("UPDATE v093_trades SET targets_json=? WHERE trade_id=?",(encoded,key))
        if db.execute("UPDATE ob_setups SET targets_json=? WHERE trade_id=? AND ob_id=?",
                      (encoded,key,row["ob_id"])).rowcount!=1:
            raise ValueError("Setup mismatch")
        db.execute("""INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json)
                      VALUES(?,?,?,?)""",(row["ob_id"],EVENT,now,json.dumps(data,allow_nan=False)))
    db.execute("INSERT INTO trading_meta VALUES('hybrid_migration_v1',?)",(str(now),))


def run():
    import sqlite3
    from urllib.request import urlopen
    from pathlib import Path
    from app.core import database
    from app.strategy.native_mode import NATIVE
    if not NATIVE or database.DB_PATH.name!="mcore-v0980-native.db":
        raise RuntimeError("Requires native paper database")
    def quotes():
        with urlopen("http://127.0.0.1:8000/api/v093/trades/active",timeout=3) as reply:
            return {r["trade_id"]:r for r in json.load(reply)["trades"]}
    def clock():
        return time.time_ns()//1_000_000
    backup=Path("data")/f"pre-hybrid-{clock()}.db"
    with database.get_db() as db, sqlite3.connect(backup) as copy:
        db.backup(copy)
        if copy.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise RuntimeError("Backup integrity failed")
    print("Verified backup",backup,flush=True)
    for _ in range(240):
        try:
            with database.get_db() as db:
                rows,plans=prepare(db,quotes(),clock())
                current=quotes()
                checked=clock()
                db.execute("BEGIN IMMEDIATE")
                now=clock()
                if now-checked>100:
                    raise Retry("Quote recheck delayed")
                before=db.execute("SELECT count(*),max(id) FROM v093_trade_events").fetchone()
                apply(db,rows,plans,current,now)
                expected={k:{**r,"targets_json":json.dumps(plans[k]["targets"])} for k,r in rows.items()}
                if active(db)!=expected or before!=db.execute(
                        "SELECT count(*),max(id) FROM v093_trade_events").fetchone():
                    raise RuntimeError("Unexpected trade or fill mutation")
            print(json.dumps(plans))
            return
        except Retry as exc:
            last=str(exc)
            time.sleep(.35)
    raise RuntimeError(last)


if __name__=="__main__":
    run()
