"""Hourly strategy execution on the original M-CORE Trade / SQLite ledger.

This module does not own market connections, API routes or database files.
Paper fills use executable bid/ask quotes. The account is selected by caller.
"""
from app.exchange.toobit import round_exit_price
from math import isfinite, isclose, nextafter
import json
import uuid
from app.trading import lab as analytics
import sqlite3
import threading
from app.core import database
import time
from app.strategy import ob_hybrid as structure
from app.trading import v093_service as ledger
from app.trading.native_retirement import retire
from app.trading.native_setups import hourly_validity, closed_source, HOUR, M15, PENDING
from app.trading.paper_risk import FEE_RATE, MARGIN_FRACTION, MAX_MARGIN_FRACTION, MAX_POSITIONS
from app.trading.recovery import net_liquidation_pnl, threshold_price

QUOTE_AGE = 5000
LEVERAGE = 5
HARD_LOSS = .25
MIN_RR = 1.5


def quote_valid(book, now):
    if not book:
        return False
    bid,ask,event,received = book
    return (all(isfinite(x) for x in (bid,ask)) and 0<bid<=ask
            and 0<=received-event<=QUOTE_AGE and 0<=now-received<=QUOTE_AGE and now-event<=QUOTE_AGE)


def sign_of(direction):
    return 1 if direction=="LONG" else -1


def net_per_unit(entry, target, sign):
    return sign*(target-entry)-FEE_RATE*(entry+target)


def ordered_targets(prices, entry, sign):
    return all(price > 0 and sign * (price - previous) > 0
               for previous, price in zip([entry, *prices], prices))


def structural_plan(symbol, ob, entry, now, margin, risk_fraction, target_context=None, *, price_tick=None):
    """Existing confirmed pivots and ATR, never historical or fictitious fills."""
    if not 0<risk_fraction<=HARD_LOSS:
        raise ValueError("risk fraction must be in (0,0.25]")
    sign=sign_of(ob.direction)
    m15=closed_source(symbol,"15m",now,M15)
    h1=closed_source(symbol,"1h",now,HOUR)
    h4=closed_source(symbol,"4h",now,4*HOUR)
    if not all((m15,h1,h4)):
        return None,"MISSING_CANDLES"
    average=structure.atr(m15)
    if not average or not isfinite(average):
        return None,"ATR_UNAVAILABLE"
    edge=ob.low if sign==1 else ob.high
    pivots=[p for p in structure.confirmed_pivots(m15,"15m")
            if p.kind==("LOW" if sign==1 else "HIGH")
            and p.pivot_timestamp>=ob.created_at
            and sign*(p.price-edge)<=0]
    if pivots:
        edge=max(pivots,key=lambda x:x.pivot_timestamp).price
    stop=edge-sign*.2*average
    quantity=margin*LEVERAGE/entry
    budget=margin*risk_fraction
    # Solve net loss including both fees at the stop; never widen a
    # protective structural stop. One ULP inward avoids rounding overshoot.
    capped=(entry*(sign+FEE_RATE)-budget/quantity)/(sign-FEE_RATE)
    if sign*(stop-capped)<0:
        stop=nextafter(capped,entry)
    stop=round_exit_price(stop,sign,price_tick)
    if stop <= 0:
        return None,"INVALID_OR_TOO_CLOSE_STOP"
    distance=ledger.initial_stop_distance(entry,stop,ob.direction)
    if not ledger.initial_stop_meets_minimum(distance):
        return None,"INVALID_OR_TOO_CLOSE_STOP"
    risk=-quantity*net_per_unit(entry,stop,sign)
    if not 0<risk<=budget+1e-10:
        return None,"INVALID_RISK_PLAN"
    if target_context is not None:
        from app.trading.smart_targets import choose_targets
        from app.market.candle_repository import load_closed_candles
        daily=load_closed_candles(symbol,"1d",now,limit=30)
        if target_context.get("engine")=="C2":
            from app.trading.smart_targets import choose_adaptive_targets
            targets,details,reason=choose_adaptive_targets(m15,h1,h4,daily,target_context.get("profile"),
                                        entry,sign,quantity,risk,target_context["gap"],now,
                                        diagnostics=target_context.setdefault("target_rejections",[]),
                                        dynamic=target_context.setdefault("dynamic",{"filled":0}),
                                        price_tick=price_tick)
        else:
            targets,details=choose_targets(m15,h1,h4,daily,target_context.get("profile"),entry,sign,
                                           quantity,risk,target_context["gap"],now,price_tick=price_tick)
            reason="NO_C1_QUALIFIED_TP1"
        target_context["details"]=details
        if targets and target_context.get("dynamic") is not None:
            target_context["dynamic"]["bucket"]=now//M15
        if not targets:
            return None,reason or "NO_C2_QUALIFIED_TP1"
        return (stop,targets,risk),None
    levels=[]
    for rows,tf in ((h1,"1h"),(h4,"4h")):
        for pivot in structure.confirmed_pivots(rows,tf):
            if pivot.kind!=("HIGH" if sign==1 else "LOW"):
                continue
            if sign*(pivot.price-entry)<=0:
                continue
            if any(sign*((c.high if sign==1 else c.low)-pivot.price)>0
                   for c in rows if c.timestamp>pivot.pivot_timestamp):
                continue
            levels.append(pivot.price)
        opposite=structure.detect_recent_bos(rows,tf,24)
        if opposite is not None and opposite.direction!=ob.direction:
            candidate=opposite.ob_candle.low if sign==1 else opposite.ob_candle.high
            if sign*(candidate-entry)>0:
                levels.append(candidate)
    if price_tick:
        levels=[round_exit_price(level,sign,price_tick) for level in levels]
    targets=select_structural_targets(levels,entry,sign,quantity,risk,average)
    if not targets:
        return None,"NO_STRUCTURAL_TARGET_AT_1_5R"
    return (stop,targets,risk),None


def select_structural_targets(levels,entry,sign,quantity,risk,average):
    """Keep up to three real levels, skipping those below net 1.5R."""
    targets=[]
    for price in sorted(set(levels),key=lambda x:sign*x):
        if quantity*net_per_unit(entry,price,sign)<MIN_RR*risk:
            continue
        if not targets or abs(price-targets[-1])>=.1*average:
            targets.append(price)
        if len(targets)==3:
            break
    return targets


def _entry_filter(setup, previous, current, now, lab=False):
    if not quote_valid(current, now):
        return "CURRENT_QUOTE_INVALID"
    event = current[2]
    confirmed = setup["retest_confirmed_at_ms"]
    if confirmed is None or not confirmed < event < setup["expires_at_ms"] or now >= setup["expires_at_ms"]:
        return "ENTRY_WINDOW"
    if setup["native_confirmation_cursor_ms"] != event // M15 * M15 - M15:
        return "CONFIRMATION_CURSOR"
    # The immediately preceding book is evidence of a retest, never a fill.
    # DataEngine clears it at disconnect and rejects queued old generations.
    if not previous or previous[3] > current[3] or not quote_valid(previous, now if lab else previous[3]):
        return "PREVIOUS_QUOTE_INVALID"
    if not directional_exit(setup, previous, current):
        return "NO_DIRECTIONAL_EXIT"
    return None


def entry_quote(setup, previous, current, now, lab=False):
    if _entry_filter(setup, previous, current, now, lab):
        return None
    bid, ask, event, received = current
    sign = sign_of(setup["direction"])
    price = ask if sign == 1 else bid
    edge = setup["entry"]
    if lab:
        mss,level=setup["native_mss_at_ms"],setup["native_mss_level"]
        if mss is not None and level is not None and event>mss and sign*(price-edge)>=0 and sign*(price-level)>=0:
            return price
        return None
    return price


def _tighten(trade,stop,stamp,reason):
    sign=sign_of(trade.direction)
    if not isfinite(stop):
        return None
    tick = getattr(trade, "price_tick", None)
    stop = round_exit_price(stop, sign, tick)
    if stop <= 0 or sign*(stop-round_exit_price(trade.stop, sign, tick))<=0:
        return None
    trade.stop=stop
    update={"timestamp":stamp,"stop":stop,"reason":reason,"cycle":1}
    trade.stop_updates.append(update)
    return {"type":"STOP_UPDATED",**update}


def confirmed_stop_close(db, trade, opened_at, as_of):
    """First closed 15m breach after the current stop became effective."""
    if trade.stop is None or trade.target_index or live_ob_stop(trade):
        return None
    effective=max(opened_at, max((u.get("timestamp", opened_at) for u in trade.stop_updates), default=opened_at))
    comparator="<" if trade.direction=="LONG" else ">"
    stop = round_exit_price(trade.stop, sign_of(trade.direction), getattr(trade, "price_tick", None))
    row=db.execute(f"""SELECT timestamp,close FROM candles
        WHERE symbol=? AND interval='15m' AND timestamp>=?
        AND timestamp<=? AND close {comparator} ?
        ORDER BY timestamp LIMIT 1""",
        (trade.symbol,effective//M15*M15,as_of//M15*M15-M15,stop)).fetchone()
    if row is None:
        return None
    return {"confirmed_at_ms":row["timestamp"]+M15,"candle_close":row["close"],"stop":stop}


HALF_R_REASON = "native_half_r_live_ob"
LOCK_REASON = "native_pre_tp1_125r_lock_050r"


def profit_lock_price(entry, sign, qty, realized, risk, tick):
    """Minimum executable price for net +0.5R, rounded toward profit."""
    raw = threshold_price(entry, sign, qty, realized, risk * .5)
    return round_exit_price(raw, -sign, tick)


def live_ob_stop(trade):
    return (not trade.target_index and bool(trade.stop_updates)
            and trade.stop_updates[-1].get("reason") in (HALF_R_REASON, LOCK_REASON))


def protective_entry(entry, sign, tick):
    return round_exit_price(entry*(sign+FEE_RATE)/(sign-FEE_RATE), -sign, tick)


def execute_quote(trade, book, now, confirmed_stop=None, observations=None):
    """Modify the existing Trade instance; caller persists events atomically."""
    if trade.status!="ACTIVE" or trade.stop is None or not quote_valid(book,now):
        return []
    bid,ask,stamp,_=book
    sign=sign_of(trade.direction)
    price=bid if sign==1 else ask
    net=net_liquidation_pnl(trade.entry,sign,trade.remaining_quantity,trade.realized_pnl,price)
    if observations is not None:
        observations.append((trade.trade_id,stamp,net))
    hard=net<=-HARD_LOSS*trade.margin_usd
    post_tp = trade.target_index > 0
    armed = post_tp or live_ob_stop(trade)
    effective = trade.stop_updates[-1]["timestamp"] if trade.stop_updates else 0
    touched = armed and stamp > effective and sign*(price-trade.stop) <= 0
    if hard or touched or (not armed and confirmed_stop is not None and confirmed_stop["confirmed_at_ms"]<=stamp):
        detail = {}
        if touched and not hard and post_tp:
            detail = {"reason":"native_post_tp_live_stop","stop":trade.stop,
                      "last_target":trade.target_index}
        elif touched and not hard:
            reason = trade.stop_updates[-1]["reason"]
            detail = {"reason":reason, "ob_edge" if reason == HALF_R_REASON else "profit_stop":trade.stop}
        elif not hard:
            detail = {"confirmation_15m":confirmed_stop}
        pnl=trade._close_fraction(1,price)
        trade.status="STOPPED OUT"
        return [{"type":"HARD_LOSS_25_PERCENT_MARGIN" if hard else "STOP_LOSS",
                 "timestamp":stamp,"price":price,"pnl":pnl,"net_pnl":trade.realized_pnl,
                 **detail}]
    # Pre-migration queued quotes can still stop a trade, never fill a new TP.
    if stamp<=getattr(trade,"targets_effective_after_ms",0):
        return []
    policy=getattr(trade,"dynamic",None)
    evidence=policy
    if policy and stamp//M15 < policy.get("bucket",0):
        evidence=policy.get("previous",policy)
    events=[]
    tick = getattr(trade, "price_tick", None)
    # Repair existing TP1 stops rounded one tick to the unprotected side.
    # Do not override a confirmed stop breach or move a stop past the live mark.
    if tick is not None and trade.target_index and trade.remaining_quantity>0:
        be=trade.entry*(sign+FEE_RATE)/(sign-FEE_RATE)
        old_be=round_exit_price(be,sign,tick)
        protected_be=round_exit_price(be,-sign,tick)
        if (not ledger.native_capacity_released(trade.direction,trade.entry,trade.stop,trade.target_index)
                and isclose(trade.stop,old_be,rel_tol=1e-12,abs_tol=0)
                and sign*(price-protected_be)>0):
            event=_tighten(trade,protected_be,stamp,"native_tp1_tick_break_even_repair")
            if event: events.append(event)
    # TP1 retains its own fill and stop handling on a simultaneous crossing.
    if (policy is not None and not trade.target_index and trade.initial_stop
            and (not trade.targets or sign*(price-round_exit_price(trade.targets[0],sign,tick)) < 0)):
        risk = -trade.initial_quantity * net_per_unit(trade.entry, trade.initial_stop, sign)
        locked = bool(trade.stop_updates and trade.stop_updates[-1].get("reason")==LOCK_REASON)
        if not locked and risk > 0 and (net >= risk*1.25 or isclose(net, risk*1.25, rel_tol=1e-12)):
            protected = profit_lock_price(trade.entry, sign, trade.remaining_quantity,
                                          trade.realized_pnl, risk, tick)
            if sign*(price-protected) > 0:
                event = _tighten(trade, protected, stamp, LOCK_REASON)
                if event: events.append(event)
        elif not locked and risk > 0 and net >= risk * .5:
            protected = getattr(trade, "ob_edge", None)
            if protected is not None and sign*(price-protected) > 0:
                event = _tighten(trade, protected, stamp, HALF_R_REASON)
                if event:
                    events.append(event)
    while trade.target_index<len(trade.targets) and sign*(
            price-round_exit_price(trade.targets[trade.target_index], sign, tick))>=0:
        i=trade.target_index
        before=trade.remaining_quantity
        if policy is not None:
            from app.trading.dynamic import partial
            if i>=policy.get("new_from",0) and stamp<=policy.get("effective",0):
                break
            fraction=partial(trade.targets,i,sign,evidence["barriers"])
        else:
            quantity=before if i==len(trade.targets)-1 else trade.initial_quantity*(.5 if i==0 else .25)
            fraction=min(1,quantity/before)
        pnl=trade._close_fraction(fraction,price)
        if policy is not None:
            # The legacy helper rounds residual dust to zero.
            trade.remaining_quantity=before*(1-fraction)
        trade.target_index+=1
        events.append({"type":f"TP{i+1}","timestamp":stamp,"price":price,"pnl":pnl,
            "target_index":trade.target_index,"cycle":1,"cycle_target":i+1,
            "fraction_remaining_closed":fraction,"fill_quantity":before-trade.remaining_quantity,
            "closed_quantity":trade.initial_quantity-trade.remaining_quantity})
        if i==0 and trade.remaining_quantity>0:
            be=trade.entry*(sign+FEE_RATE)/(sign-FEE_RATE)
            be=round_exit_price(be,-sign,tick)
            event=_tighten(trade,be,stamp,"native_tp1_fee_adjusted_entry")
            if event: events.append(event)
        if policy is not None and i>=2:
            from app.trading.dynamic import tighten
            event=tighten(trade,stamp,evidence.get("swings",[]))
            if event: events.append(event)
        if trade.remaining_quantity==0:
            trade.status="TARGET HIT"
            events.append({"type":"TRADE_CLOSED","timestamp":stamp,"price":price})
            break
    return events


def trail_active(now):
    """Legacy trailing. Dynamic C2 manages closed pivots in its own worker."""
    from app.trading.dynamic import enabled
    if enabled():
        return
    with ledger.get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        rows=db.execute("""SELECT trade_id,symbol,opened_at_ms FROM v093_trades
            WHERE status='ACTIVE' AND target_index>=2 AND stop_loss IS NOT NULL""").fetchall()
        for row in rows:
            trade=ledger._load_trade(row["trade_id"])
            if confirmed_stop_close(db,trade,row["opened_at_ms"],now) is not None:
                continue  # Do not replace a breached stop before the next executable quote.
            candles=closed_source(row["symbol"],"15m",now,M15)
            if not candles:
                continue
            average=structure.atr(candles)
            if not average:
                continue
            sign=sign_of(trade.direction)
            pivots=[p for p in structure.confirmed_pivots(candles,"15m")
                    if p.kind==("LOW" if sign==1 else "HIGH")
                    and p.pivot_timestamp>=row["opened_at_ms"]]
            if not pivots:
                continue
            level=max(pivots,key=lambda p:p.pivot_timestamp).price-sign*.2*average
            if sign*(candles[-1].close-level)<=0:
                continue
            event=_tighten(trade,level,candles[-1].timestamp+M15,"native_tp2_swing")
            if event:
                ledger._save_trade(trade,event["timestamp"],[event])


def direction_still_dominant(evaluation,direction):
    """At entry require strict dominance, not the original setup score floor."""
    if not isinstance(evaluation,dict) or direction not in ("LONG","SHORT"):
        return False
    same=evaluation.get(direction.lower()+"_score")
    opposite=evaluation.get(("short" if direction=="LONG" else "long")+"_score")
    if not all(isinstance(v,(int,float)) and not isinstance(v,bool)
               and isfinite(v) and 0<=v<=100 for v in (same,opposite)):
        return False
    return same>opposite


def _entry_reject(db,setup,reason,stamp,details=None):
    db.execute("""UPDATE ob_setups SET native_entry_reason=?,
        native_entry_reason_at_ms=? WHERE ob_id=? AND status=?""",
        (reason,stamp,setup["ob_id"],PENDING))
    ledger._record_setup_event(setup["ob_id"],"ENTRY_REJECTED",stamp,
                               {"reason":reason,**(details or {})})
    return False


def directional_exit(setup, previous, current):
    # Detect the crossing before execution filters (age, admission, data lag).
    if not previous or not current:
        return False
    confirmed = setup["retest_confirmed_at_ms"]
    last = setup.get("native_entry_reason_at_ms") or 0
    if confirmed is None or not max(confirmed,last) < previous[2] < current[2] < setup["expires_at_ms"]:
        return False
    sign = sign_of(setup["direction"])
    index = 1 if sign == 1 else 0
    before, price = previous[index], current[index]
    return (all(isfinite(x) and x > 0 for x in (before, price))
            and setup["ob_low"] <= before <= setup["ob_high"]
            and sign*(price-setup["entry"]) > 0)


def _activate(db,setup,price,book,now,risk_fraction,live=False,connected=lambda: True,observations=None,price_tick=None):
    """Native admission and insertion into the existing v093 tables."""
    stamp=book[2]
    qualified,initial_reason=ledger.signal_score_gate(setup["score"],setup["direction_score"])
    if not qualified:
        return _entry_reject(db,setup,initial_reason or "INITIAL_SCORE_GATE",stamp)
    latest=stamp//HOUR*HOUR-HOUR
    evaluation=ledger.get_evaluation_for_source(setup["symbol"],latest)
    direction=setup["direction"]
    if not direction_still_dominant(evaluation,direction):
        return _entry_reject(db,setup,"DIRECTION_NOT_DOMINANT" if evaluation else "EVALUATION_MISSING",stamp,{"long":(evaluation or {}).get("long_score"),"short":(evaluation or {}).get("short_score")})
    # The setup floor applies to the original score. Check the latest closed hour separately.
    entry_dir = evaluation[direction.lower()+"_score"]
    if not 60 <= entry_dir <= 80:
        reason = "ENTRY_DIR_BELOW_60" if entry_dir < 60 else "ENTRY_DIR_ABOVE_80"
        return _entry_reject(db,setup,reason,stamp,{"direction_score":entry_dir})
    from app.trading.breadth import snapshot
    breadth = snapshot(db, stamp)
    if not breadth['ready'] or direction in breadth['blocked']:
        reason = 'MARKET_BREADTH_35' if breadth['ready'] else 'BREADTH_DATA_PENDING'
        return _entry_reject(db,setup,reason,stamp,breadth)
    active=db.execute("SELECT * FROM v093_trades WHERE status='ACTIVE'").fetchall()
    used=[r for r in active if not ledger.native_capacity_released(r["direction"],r["entry_price"],r["stop_loss"],r["target_index"])]
    if len(used)>=MAX_POSITIONS:
        return _entry_reject(db,setup,"MAX_POSITIONS",stamp)
    if any(r["symbol"]==setup["symbol"] for r in active):
        return _entry_reject(db,setup,"SYMBOL_ALREADY_ACTIVE",stamp)
    slots=ledger.btc_snapshot(db,stamp)
    if any(v.get("status")!="VALID" for v in slots["intervals"].values()):
        return _entry_reject(db,setup,"BTC_ALIGNMENT_UNAVAILABLE",stamp)
    if sum(r["direction"]==direction for r in used)>=slots[direction.lower()+"_slots"]:
        return _entry_reject(db,setup,"DIRECTION_CAPACITY_FULL",stamp)
    # Other held markets may be quiet. Their last valid executable marks
    # remain available for equity; the entry market itself must be fresh.
    if not quote_valid(book,now):
        return _entry_reject(db,setup,"ENTRY_QUOTE_STALE",stamp)
    for row in active:
        quote=db.execute("SELECT bid,ask FROM market_tickers WHERE symbol=?",(row["symbol"],)).fetchone()
        if not quote or not all(v is not None and isfinite(v) and v>0 for v in quote) or quote["bid"]>quote["ask"]:
            return _entry_reject(db,setup,"ACTIVE_QUOTE_MISSING",stamp,{"symbol":row["symbol"]})
    equity=sum(ledger.account_values())
    margin=equity*MARGIN_FRACTION
    if margin<=0 or sum(ledger.remaining_margin_usd(r) for r in active)+margin>equity*MAX_MARGIN_FRACTION:
        return _entry_reject(db,setup,"MARGIN_CAPACITY",stamp)
    ob=ledger._ob_from_row(setup)
    import os
    target_context=None
    target_engine=os.environ.get("MCORE_TARGET_ENGINE","LEGACY")
    if target_engine in ("C1","C2"):
        same=evaluation.get(direction.lower()+"_score")
        other=evaluation.get(("short" if direction=="LONG" else "long")+"_score")
        target_context={"engine":target_engine,"gap":same-other,"profile":evaluation.get("target_profile")}
    args=(setup["symbol"],ob,price,stamp,margin,risk_fraction)
    if target_context is not None:
        args += (target_context,)
    plan,reason=structural_plan(*args, **({"price_tick":price_tick} if price_tick else {}))
    if plan is None:
        return _entry_reject(db,setup,reason or "PLAN_UNAVAILABLE",stamp,{"entry":price,
            "target_rejections":(target_context or {}).get("target_rejections",[])})
    if live and (not connected() or not quote_valid(book,time.time_ns()//1_000_000)):
        return _entry_reject(db,setup,"QUOTE_EXPIRED_DURING_CHECK",stamp)
    stop,targets,risk=plan
    sign=sign_of(direction)
    if price_tick:
        targets=[round_exit_price(target,sign,price_tick) for target in targets]
        if not ordered_targets(targets,price,sign):
            return _entry_reject(db,setup,"TARGETS_COLLIDE_ON_PRICE_GRID",stamp)
    mark=book[0] if sign==1 else book[1]
    if sign*(mark-stop)<=0:
        return _entry_reject(db,setup,"SPREAD_BEYOND_STOP",stamp)
    trade=structure.Trade(uuid.uuid4().hex,setup["symbol"],direction,price,margin,LEVERAGE)
    trade.initial_stop=trade.stop=stop
    trade.targets=targets
    trade.realized_pnl=-price*trade.initial_quantity*FEE_RATE
    trade.stop_updates=[{"timestamp":stamp,"stop":stop,"reason":"native_structural_initial_stop","reference_price":price}]
    opening_net=net_liquidation_pnl(price,sign,trade.remaining_quantity,trade.realized_pnl,mark)
    if opening_net<=-HARD_LOSS*margin:
        return _entry_reject(db,setup,"SPREAD_EXCEEDS_RISK",stamp)
    db.execute("""INSERT INTO v093_trades(trade_id,ob_id,symbol,direction,entry_price,
        margin_usd,leverage,initial_quantity,remaining_quantity,initial_stop,stop_loss,
        targets_json,target_index,realized_pnl,status,opened_at_ms,stop_updates_json,
        entry_ob_score,direction_score,direction_score_json,btc_sma_snapshot_json,cycle_entry_price)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (trade.trade_id,setup["ob_id"],trade.symbol,direction,price,margin,LEVERAGE,
         trade.initial_quantity,trade.remaining_quantity,stop,stop,json.dumps(targets),0,
         trade.realized_pnl,"ACTIVE",stamp,json.dumps(trade.stop_updates),setup["score"],
         evaluation.get(direction.lower()+"_score"),json.dumps(evaluation.get(direction.lower()+"_breakdown") or {}),
         json.dumps(slots),price))
    db.execute("""UPDATE ob_setups SET status='ACTIVE',entry_activated_at_ms=?,margin_usd=?,
        trade_id=?,initial_stop=?,stop_set_at_ms=?,targets_json=?,native_entry_reason=NULL,native_entry_reason_at_ms=NULL WHERE ob_id=?""",
        (stamp,margin,trade.trade_id,stop,stamp,json.dumps(targets),setup["ob_id"]))
    ledger._record_setup_event(setup["ob_id"],"TRADE_ACTIVATED",stamp,
        {"trade_id":trade.trade_id,"entry":price,"margin_usd":margin,"initial_risk":risk,
         "targets":targets,"stop":stop,"entry_direction_score":entry_dir,"setup_direction_score":setup["direction_score"],
         "execution_quote":"ASK" if sign==1 else "BID",
         "lab_revision":ledger.STRATEGY_REVISION+("@C2-dynamic-DIR60-80" if target_engine=="C2" else "@24c231e"),
         "dynamic":(target_context or {}).get("dynamic"),
         "target_engine":target_context["engine"] if target_context is not None else "LEGACY",
         "target_method":target_context["details"][0].get("method","STRUCTURAL") if target_context is not None and target_context.get("details") else "LEGACY",
         "target_rejections":(target_context or {}).get("target_rejections",[]),
         "target_details":target_context.get("details",[]) if target_context is not None else []})
    if (target_context or {}).get("dynamic") is not None:
        from app.trading.dynamic import store
        store(db,trade.trade_id,target_context["dynamic"])
    ledger._save_trade(trade,stamp,[{"type":"INITIAL_STOP_SET","timestamp":stamp,"stop":stop,
        "risk":risk},{"type":"ENTRY","timestamp":stamp,"price":price}])
    if observations is not None:
        observations.append((trade.trade_id,stamp,opening_net,True))
    return True


_reader = threading.local()


def _has_candidate(symbols):
    # Executor-thread only. Autocommit reads see each committed setup change.
    path = database.DB_PATH.resolve()
    if getattr(_reader, "path", None) != path:
        _reader.db = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True,
                                     timeout=30, isolation_level=None)
        _reader.path = path
    db = _reader.db
    try:
        if db.execute("""SELECT 1 FROM v093_trades WHERE status='ACTIVE'
                AND symbol IN (SELECT value FROM json_each(?)) LIMIT 1""",(symbols,)).fetchone():
            return True
        return db.execute("""SELECT 1 FROM ob_setups WHERE status=?
            AND retest_confirmed_at_ms IS NOT NULL AND native_confirmation_cursor_ms IS NOT NULL
            AND symbol IN (SELECT value FROM json_each(?)) LIMIT 1""",(PENDING,symbols)).fetchone()
    except sqlite3.Error:
        db.close()
        _reader.path = None
        raise


def process_native_books(books, previous, now, entry_enabled, risk_fraction, lab=False, live=False, eligible_symbols=None, connected=lambda: True, valid_symbol=lambda symbol: True, price_ticks=None):
    if not books:
        return
    symbols=json.dumps(list(books))
    # No writer lock for irrelevant market batches. Re-read all candidates
    # inside the original transaction when any active/armed symbol matches.
    try:
        if not _has_candidate(symbols):
            return
    except sqlite3.Error:
        # A failed preflight must not consume a tick. Use the full transaction.
        pass
    observations=[]
    with ledger.get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        active=db.execute("""SELECT t.trade_id,t.symbol,t.opened_at_ms,s.entry AS ob_edge
            FROM v093_trades t LEFT JOIN ob_setups s ON s.ob_id=t.ob_id
            WHERE t.status='ACTIVE' AND t.symbol IN (SELECT value FROM json_each(?))""",(symbols,)).fetchall()
        waiting=db.execute("""SELECT * FROM ob_setups WHERE status=?
            AND retest_confirmed_at_ms IS NOT NULL AND native_confirmation_cursor_ms IS NOT NULL
            AND symbol IN (SELECT value FROM json_each(?))""",(PENDING,symbols)).fetchall()
        if not active and not waiting:
            return
        for row in active:
            book=books[row["symbol"]]
            if not valid_symbol(row["symbol"]) or book[2]<=row["opened_at_ms"]:
                continue
            trade=ledger._load_trade(row["trade_id"])
            trade.ob_edge = row["ob_edge"]
            trade.price_tick = (price_ticks or {}).get(trade.symbol)
            last=db.execute("SELECT MAX(timestamp_ms) FROM v093_trade_events WHERE trade_id=?",(trade.trade_id,)).fetchone()[0]
            if last is not None and book[2]<=last:
                continue
            from app.trading.dynamic import enabled, policy_for
            if enabled():
                trade.dynamic=policy_for(db,trade.trade_id)
                if trade.dynamic is None:
                    # Migration pending. Stops and hard loss remain live.
                    trade.targets_effective_after_ms=book[2]
            confirmation=confirmed_stop_close(db,trade,row["opened_at_ms"],book[2])
            if not connected():
                break
            events=execute_quote(trade,book,time.time_ns()//1_000_000 if live else now,confirmation,observations)
            if events and connected() and valid_symbol(row["symbol"]):
                ledger._save_trade(trade,book[2],events)
        for row in waiting:
            setup=dict(row)
            symbol = setup["symbol"]
            from app.exchange.toobit import stable_base
            if stable_base(symbol):
                continue
            book, prior = books[symbol], previous.get(symbol)
            stamp = book[2]
            clock = time.time_ns()//1_000_000 if live else now
            price = entry_quote(setup, prior, book, clock, lab=lab)
            if price is None and (lab or not directional_exit(setup, prior, book)):
                continue
            validity = hourly_validity(db, setup, stamp)
            if validity == "INVALIDATED":
                continue
            key = setup["ob_id"]
            if db.execute("""SELECT 1 FROM native_retired_ob WHERE ob_id=?
                    UNION ALL SELECT 1 FROM v093_trades WHERE ob_id=?""",(key,key)).fetchone():
                db.execute("UPDATE ob_setups SET status='EXPIRED' WHERE ob_id=? AND status=?",
                           (key,PENDING))
                continue
            reason = validity
            if not connected() or not valid_symbol(symbol):
                reason = "CONNECTION_CHANGED"
            elif not entry_enabled or (eligible_symbols is not None and symbol not in eligible_symbols):
                reason = "ENTRY_DISABLED"
            elif price is None:
                reason = "ENTRY_EXECUTION_FILTER"
            if reason:
                details = None
                if reason == "ENTRY_EXECUTION_FILTER":
                    details = {
                        "filter": _entry_filter(setup, prior, book, clock, lab),
                        "previous_age_ms": clock - prior[2],
                        "previous_transport_ms": prior[3] - prior[2],
                        "current_transport_ms": book[3] - stamp,
                        "queue_and_processing_ms": clock - book[3],
                        "cursor_ms": setup["native_confirmation_cursor_ms"],
                        "required_cursor_ms": stamp // M15 * M15 - M15,
                    }
                _entry_reject(db,setup,reason,stamp,details)
                continue
            tick = (price_ticks or {}).get(symbol)
            if price_ticks is not None and tick is None:
                _entry_reject(db,setup,"PRICE_TICK_UNAVAILABLE",stamp)
                continue
            if _activate(db,setup,price,book,clock,risk_fraction,live=live,price_tick=tick,
                         connected=lambda: connected() and valid_symbol(symbol),observations=observations):
                if not retire(db,[key]):
                    raise RuntimeError("OB was already retired")
    analytics.publish(observations)
