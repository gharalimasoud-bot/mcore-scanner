"""Paper C2 rolling plans. Only the native quote worker can execute fills."""
import asyncio
import json
import logging
from math import isfinite
import os
import time

from app.trading import v093_service as ledger
from app.trading import native_execution as ex
from app.trading import hybrid_migration as migration
from app.trading import smart_targets as targets
from app.trading.native_setups import M15
from app.trading.target_audit import read_plan

log = logging.getLogger(__name__)


def enabled():
    return os.environ.get("MCORE_TARGET_ENGINE") == "C2"


def init():
    with ledger.get_db() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS dynamic_plans(
            trade_id TEXT PRIMARY KEY, policy TEXT NOT NULL)""")


def store(db, key, policy):
    db.execute("""INSERT INTO dynamic_plans VALUES(?,?)
        ON CONFLICT(trade_id) DO UPDATE SET policy=excluded.policy""",
        (key, json.dumps(policy, allow_nan=False)))


def policy_for(db, key):
    row = db.execute("SELECT policy FROM dynamic_plans WHERE trade_id=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def partial(prices, index, sign, barriers):
    if index+1 < len(prices) and any(
            sign*(b-prices[index]) > 0 and sign*(prices[index+1]-b) > 0 for b in barriers):
        return .75
    return .5


def tighten(trade, now, swings):
    n = trade.target_index
    if n < 3:
        return None
    sign = ex.sign_of(trade.direction)
    lower = trade.entry if n == 3 else trade.targets[n-4]
    upper = trade.targets[n-3]
    # Newest confirmed pivot first. Bounds are prices, mirrored for shorts.
    level = next((p for p in swings if sign*(p-lower)>0 and sign*(upper-p)>0), lower)
    return ex._tighten(trade, level, now, f"native_tp{n}_swing" if level != lower
                       else f"native_tp{n}_fallback")


def closed_swings(row, candles, now):
    kind = "LOW" if row["direction"]=="LONG" else "HIGH"
    return [p.price for p in reversed(ex.structure.confirmed_pivots(candles,"15m"))
            if p.kind==kind and p.pivot_timestamp>=row["opened_at_ms"] and p.confirmed_timestamp<=now]


def refresh_stop(row, now, price_tick=None):
    """Stop management does not depend on quote availability or target discovery."""
    candles=ex.closed_source(row["symbol"],"15m",now,M15)
    if not candles:
        return
    swings=closed_swings(row,candles,now)
    with ledger.get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        trade=ledger._load_trade(row["trade_id"])
        trade.price_tick = price_tick
        if trade.status!="ACTIVE" or trade.target_index!=row["target_index"]:
            return
        if not ex.confirmed_stop_close(db,trade,row["opened_at_ms"],now):
            event=tighten(trade,now,swings)
            if event:
                ledger._save_trade(trade,now,[event])


def removed_first(db, row):
    """Recover only a pending TP1 removed by the earlier barrier migration."""
    if row["target_index"] or json.loads(row["targets_json"]):
        return None
    event=db.execute("""SELECT details_json FROM v093_setup_events
        WHERE ob_id=? AND event_type='DYNAMIC_TARGETS_UPDATED'
        ORDER BY id DESC LIMIT 1""",(row["ob_id"],)).fetchone()
    if event:
        data=json.loads(event[0])
        if (data.get("trade_id")==row["trade_id"] and data.get("target_index")==0
                and data.get("targets")==[] and data.get("old_targets")
                and (data.get("reason") or "").startswith("C2_PATH_BLOCKED_")):
            return data["old_targets"][0], (data.get("old_methods") or ["LEGACY"])[0]
    return None


def prepare(row, activation, methods, prior, now, mark, removed=None, *, price_tick=None):
    filled = row["target_index"]
    old = json.loads(row["targets_json"])
    rebuild = bool(prior and prior.get("rebuild_pending") == targets.TARGET_POLICY)
    keep = filled if prior is None or rebuild else len(old)
    policy = dict(filled=filled, bucket=now//M15, active_position=True)
    # Grandfather the original pending TP1, never a new fill or a crossed quote.
    first = (old[0],methods[0]) if old and prior is None else removed
    sign = ex.sign_of(row["direction"])
    if first is not None and isfinite(first[0]):
        first = (ex.round_exit_price(first[0],sign,price_tick),first[1])
    restore = (not filled and not keep and first is not None and isfinite(first[0])
               and first[0]>0 and sign*(first[0]-mark)>0
               and sign*(first[0]-row["entry_price"])>0)
    def select(m15, *args, **kw):
        policy["swings"] = closed_swings(row,m15,now)
        kw["locked"] = [dict(price=p, method=methods[i], target=i+1, executed=i<filled)
                        for i,p in enumerate(old[:keep])]
        if restore:
            kw["locked"].append(dict(price=first[0],method=first[1],target=1,executed=False))
        return targets.choose_adaptive_targets(m15, *args, dynamic=policy, price_tick=price_tick, **kw)
    data = migration.plan(row, activation, now, mark, selector=select)
    if price_tick:
        prices = data["targets"]
        previous = ex.round_exit_price(old[keep-1],sign,price_tick) if keep else row["entry_price"]
        if not ex.ordered_targets(prices[keep:],previous,sign):
            raise ValueError("Dynamic targets collide on the price grid")
    if "barriers" not in policy:
        raise ValueError("Incomplete target context")
    if rebuild:
        if len(data["targets"]) < filled + 3:
            raise ValueError("Incomplete replacement plan")
        data["target_policy"] = targets.TARGET_POLICY
    data["old_methods"] = methods
    data["changes"] = [dict(target=i+1, old=old[i] if i<len(old) else None,
                            new=data["targets"][i] if i<len(data["targets"]) else None,
                            reason="EXECUTED_LOCKED" if i<filled else "DYNAMIC_DISCOVERY")
                       for i in range(max(len(old),len(data["targets"])))]
    if restore:
        data["changes"][0]["reason"]="PRESERVED_ACTIVE_TP1"
    return data, policy


def publish(db, row, prior, data, policy, now, book, *, live=None, price_tick=None):
    key = row["trade_id"]
    # Revalidate the snapshot after computation, under the same lock as fills.
    db.execute("BEGIN IMMEDIATE")
    if live is not None:
        now=clock()
        book=live()
        if not ex.quote_valid(book,now):
            return False
    current = db.execute("SELECT * FROM v093_trades WHERE trade_id=?", (key,)).fetchone()
    if (not current or dict(current)!=row or row["status"]!="ACTIVE"
            or policy_for(db,key)!=prior or now//M15!=policy["bucket"]):
        return False
    sign = ex.sign_of(row["direction"])
    old = json.loads(row["targets_json"])
    prices = data["targets"]
    rebuild = bool(prior and prior.get("rebuild_pending") == targets.TARGET_POLICY)
    keep = row["target_index"] if prior is None or rebuild else len(old)
    if prices[:keep]!=old[:keep] or len(prices)<keep:
        raise ValueError("Attempted to change locked prices")
    if prior is None or rebuild or prices!=old:
        if not ex.quote_valid(book,now) or any(sign*(p-book[0 if sign==1 else 1])<=0
                                              for p in prices[keep:]):
            return False
        policy.update(new_from=keep, effective=now)
        data.update(effective_after_ms=now, quote_ms=book[2])
        encoded = json.dumps(prices, allow_nan=False)
        db.execute("UPDATE v093_trades SET targets_json=? WHERE trade_id=?", (encoded,key))
        if db.execute("UPDATE ob_setups SET targets_json=? WHERE trade_id=? AND ob_id=?",
                      (encoded,key,row["ob_id"])).rowcount!=1:
            raise ValueError("Mismatched active setup")
        ledger._record_setup_event(row["ob_id"],"DYNAMIC_TARGETS_UPDATED",now,data)
    else:
        policy.update(new_from=prior.get("new_from",0), effective=prior.get("effective",0))
    # A queued quote from the preceding candle must see its original evidence.
    if prior and prior.get("bucket")!=policy["bucket"]:
        policy["previous"]={k:prior.get(k,[]) for k in ("barriers","swings")}
    elif prior and "previous" in prior:
        policy["previous"]=prior["previous"]
    store(db,key,policy)
    if row["target_index"]>=3:
        trade=ledger._load_trade(key)
        trade.price_tick = price_tick
        if not ex.confirmed_stop_close(db,trade,row["opened_at_ms"],now):
            event=tighten(trade,now,policy["swings"])
            if event:
                ledger._save_trade(trade,now,[event])
    return True


def clock():
    return time.time_ns()//1_000_000


def refresh(engine):
    now=clock()
    with ledger.get_db() as db:
        rows=migration.active(db)
    for key,row in rows.items():
        try:
            symbol=row["symbol"]
            tick = getattr(engine, "native_price_ticks", {}).get(symbol)
            with ledger.get_db() as db:
                prior=policy_for(db,key)
                removed=removed_first(db,row)
                if prior and not prior.get("rebuild_pending") and prior.get("exit_rule")==targets.EXIT_RULE and not removed and (prior.get("bucket"),prior["filled"])==(now//M15,row["target_index"]):
                    continue
                activation=migration.original(db,row)
                methods=read_plan(db,row)["target_methods"]
            if row["target_index"]>=3 and (not prior or prior.get("bucket")!=now//M15):
                refresh_stop(row,now,tick)
            if hasattr(engine, "native_price_ticks") and tick is None:
                continue
            generation=engine.connection_generation
            book=engine.execution_books.get(symbol)
            if not ex.quote_valid(book,now):
                continue
            mark=book[0 if row["direction"]=="LONG" else 1]
            data,policy=prepare(row,activation,methods,prior,now,mark,removed,price_tick=tick)
            if not engine.running or generation!=engine.connection_generation:
                continue
            with ledger.get_db() as db:
                publish(db,row,prior,data,policy,clock(),book,price_tick=tick,
                        live=lambda: engine.execution_books.get(symbol)
                        if engine.running and generation==engine.connection_generation else None)
        except Exception:
            log.exception("Dynamic discovery deferred for %s",key)


async def monitor(engine):
    while engine.running:
        try:
            await asyncio.to_thread(refresh,engine)
        except Exception:
            log.exception("Dynamic discovery cycle failed")
        await asyncio.sleep(1)
