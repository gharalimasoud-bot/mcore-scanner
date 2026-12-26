"""One-time offline Paper migration. Back up and stop service before applying.
Use contiguous closed OHLC bars (ms, O,H,L,C) and venue ticks per trade.
Preserve entries, sizes and fills until superseded by a tighter exit.
"""
from decimal import Decimal
import gzip
import json
import math
import sqlite3
import time
from contextlib import closing

from app.trading.half_r_replay import rebuild_from
from app.trading.native_execution import (FEE_RATE, M15, HALF_R_REASON, LOCK_REASON,
    sign_of, net_per_unit, profit_lock_price)


def replay(t, events, data, now):
    """Estimate only the new stop. Do not trade on a pre-entry or partial bar."""
    sign = sign_of(t['direction'])
    entry, qty = t['entry_price'], t['initial_quantity']
    risk = -qty * net_per_unit(entry, t['initial_stop'], sign)
    history = json.loads(t['stop_updates_json'])
    arm = next((u for u in history if u['reason'] == HALF_R_REASON), None)
    if not arm:
        return None
    step, tick = data['step'], Decimal(data['tick'])
    if step not in (60000,180000,300000) or tick <= 0 or risk <= 0:
        raise ValueError('Invalid risk or grid')
    stop = profit_lock_price(entry, sign, qty, -entry*qty*FEE_RATE, risk, tick)
    target = json.loads(t['targets_json'])[0]
    tp = next((e['timestamp_ms'] for e in events if e['event_type']=='TP1'), None)
    end = t['closed_at_ms'] or now
    cutoff = tp or end
    offset = sign * float(tick)
    update = None
    prev = None
    for tm, op, hi, lo, cl in data['bars']:
        if tm+step > cutoff:
            break
        if prev is not None and tm != prev+step:
            raise ValueError('Non-contiguous evidence')
        prev = tm
        if tm < max(t['opened_at_ms'],arm['timestamp']):
            continue
        if not (0 < lo <= min(op,cl) <= max(op,cl) <= hi):
            raise ValueError('Invalid candle')
        best = (hi if sign==1 else lo)-offset
        adverse = (lo if sign==1 else hi)-offset
        first = update is None
        if first:
            if qty*net_per_unit(entry,best,sign) < 1.25*risk:
                continue
            if sign*(best-target)>=0 or sign*(best-stop)<=0:
                return None
            update = dict(timestamp=tm+step-1,stop=stop,reason=LOCK_REASON,cycle=1,
                          estimated=True,source_bar_ms=tm,bar_ms=step)
            # Do not use the adverse wick before the trigger.
            adverse = cl-offset
        if sign*(adverse-stop)<=1e-14:
            fill = stop if first or sign*(op-offset-stop)>=0 else op-offset
            if first:
                update['timestamp'] -= 1
            return update, (tm+step-1,round(fill-offset,14),None)
    if prev is None or cutoff-(prev+step)>max(step,120000 if not t['closed_at_ms'] else step):
        raise ValueError('Incomplete path: '+t['symbol'])
    if not update:
        return None
    if tp:
        # Keep the more protective stop at TP1. After handoff use normal 15m
        # confirmation until an existing trailing update overtakes it.
        until = min([u['timestamp'] for u in history if u['timestamp']>=tp and
                     sign*(u['stop']-stop)>0]+[end])
        for tm,op,hi,lo,cl in data['bars']:
            stamp = tm+step
            if stamp >= until:
                break
            if stamp<=tp or stamp%M15 or sign*(cl-stop)>=0:
                continue
            prior = next((e for e in events if e['event_type']=='STOP_LOSS'
                          and e['timestamp_ms']>=stamp and
                          e['details'].get('confirmation_15m',{}).get('confirmed_at_ms')==stamp),None)
            if prior:
                return update,(prior['timestamp_ms'],prior['price'],stamp)
            nxt = next((r for r in data['bars'] if r[0]==stamp), None)
            if not nxt:
                raise ValueError('Missing post-close price')
            return update,(stamp,round(nxt[1]-offset,14),stamp)
    return update,None


def rewrite(db,t,events,update,exit_info):
    key,sign = t['trade_id'],sign_of(t['direction'])
    stamp,stop = update['timestamp'],update['stop']
    old=json.loads(t['stop_updates_json'])
    history = [u for u in old if u['timestamp']<stamp]+[update]
    end,price,confirmed = exit_info or (t['closed_at_ms'],None,None)
    for u in old:
        if u['timestamp']>=stamp and (not end or u['timestamp']<end) and sign*(u['stop']-history[-1]['stop'])>0:
            history.append(u)
    for e in events:
        if e['event_type']=='STOP_UPDATED' and e['timestamp_ms']>=stamp:
            db.execute('DELETE FROM v093_trade_events WHERE id=?',(e['id'],))
    for u in history:
        if u['timestamp']>=stamp:
            db.execute("""INSERT INTO v093_trade_events(trade_id,event_type,timestamp_ms,details_json)
              VALUES(?,'STOP_UPDATED',?,?)""",(key,u['timestamp'],json.dumps(dict(u,type='STOP_UPDATED'))))
    db.execute('UPDATE v093_trades SET stop_updates_json=?,stop_loss=? WHERE trade_id=?',
               (json.dumps(history),history[-1]['stop'],key))
    db.execute('UPDATE ob_setups SET stop_set_at_ms=? WHERE trade_id=?',(history[-1]['timestamp'],key))
    if not exit_info:
        return
    if not t['closed_at_ms']:
        raise ValueError('Active exit needs fresh evidence and review')
    db.execute('DELETE FROM v093_trade_events WHERE trade_id=? AND timestamp_ms>=?',(key,end))
    db.execute("""DELETE FROM v093_setup_events WHERE ob_id=? AND timestamp_ms>=?
                 AND event_type IN ('DYNAMIC_TARGETS_UPDATED','HYBRID_TARGETS_UPDATED')""",(t['ob_id'],end))
    plan=db.execute("""SELECT details_json FROM v093_setup_events WHERE ob_id=? AND timestamp_ms<?
             AND event_type IN ('TRADE_ACTIVATED','DYNAMIC_TARGETS_UPDATED','HYBRID_TARGETS_UPDATED')
             ORDER BY timestamp_ms DESC,id DESC LIMIT 1""",(t['ob_id'],end)).fetchone()
    targets=json.dumps(json.loads(plan[0])['targets'])
    kept=[e for e in events if e['event_type'].startswith('TP') and e['timestamp_ms']<end]
    qty=t['initial_quantity']
    rem=qty-(kept[-1]['details']['closed_quantity'] if kept else 0)
    fees=price*rem*FEE_RATE
    pnl=sign*(price-t['entry_price'])*rem-fees
    net=pnl+sum(e['pnl'] for e in kept)-qty*t['entry_price']*FEE_RATE
    fees+=sum(e['details']['fill_quantity']*e['price']*FEE_RATE for e in kept)
    detail=dict(timestamp=end,type='STOP_LOSS',price=price,pnl=pnl,net_pnl=net,
                estimated=True,profit_stop=stop,reason=LOCK_REASON)
    if confirmed:
        cl=db.execute("SELECT close FROM candles WHERE symbol=? AND interval='15m' AND timestamp=?",
                      (t['symbol'],confirmed-M15)).fetchone()
        if not cl or sign*(cl[0]-stop)>=0:
            raise ValueError('Missing or inconsistent close')
        detail.update(confirmation_15m=dict(confirmed_at_ms=confirmed,candle_close=cl[0],stop=stop))
    db.execute("""INSERT INTO v093_trade_events(trade_id,event_type,timestamp_ms,price,pnl,details_json)
                 VALUES(?,'STOP_LOSS',?,?,?,?)""",(key,end,price,pnl,json.dumps(detail)))
    db.execute("""UPDATE v093_trades SET closed_at_ms=?,realized_pnl=?,exit_fees=?,remaining_quantity=0,
                 targets_json=?,target_index=?,capacity_released=?,stop_pending_since_ms=NULL
                 WHERE trade_id=? AND status='STOPPED OUT'""",
               (end,net,fees,targets,len(kept),int(bool(kept)),key))
    db.execute("UPDATE ob_setups SET targets_json=?,stop_pending_since_ms=NULL WHERE trade_id=?",(targets,key))
    db.execute("DELETE FROM dynamic_plans WHERE trade_id=?",(key,))


def migrate(path, evidence):
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='demo_orders'").fetchone():
            raise ValueError('Only Paper fills supported')
        db.execute("""CREATE TABLE profit_lock_replay(trade_id TEXT PRIMARY KEY, applied_ms INTEGER,
                   result TEXT, original_json TEXT, replay_json TEXT)""")
        trades=[dict(r) for r in db.execute('SELECT * FROM v093_trades ORDER BY opened_at_ms')]
        if set(evidence)!=set(t['trade_id'] for t in trades):
            raise ValueError('Inventory changed')
        now=time.time_ns()//1000000
        for t in trades:
            key=t['trade_id']
            data=evidence[key]
            if any(t[k]!=data[k] for k in ('symbol','opened_at_ms','closed_at_ms','entry_price','target_index','initial_stop','initial_quantity','direction','stop_loss')):
                raise ValueError('Trade changed: '+t['symbol'])
            events=[dict(r) for r in db.execute('SELECT * FROM v093_trade_events WHERE trade_id=? ORDER BY timestamp_ms,id',(key,))]
            for e in events:
                e['details']=json.loads(e['details_json'])
            archive=dict(trade=t,events=events,setup_events=[dict(r) for r in db.execute('SELECT * FROM v093_setup_events WHERE ob_id=?',(t['ob_id'],))])
            plan=replay(t,events,data,now)
            result='unchanged'
            if plan:
                rewrite(db,t,events,*plan)
                result='locked' if not plan[1] else 'confirmed_exit' if plan[1][2] else 'live_exit'
                print(t['symbol'],result,plan[0]['stop'],plan[1])
            db.execute('INSERT INTO profit_lock_replay VALUES(?,?,?,?,?)',(key,now,result,json.dumps(archive),json.dumps(plan)))
        rebuild_from(db,now,0)
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('Invalid foreign key')
        for t in db.execute('SELECT * FROM v093_trades'):
            ev=list(db.execute('SELECT * FROM v093_trade_events WHERE trade_id=?',(t['trade_id'],)))
            if sum(e['event_type'].startswith('TP') for e in ev)!=t['target_index'] or any(e['timestamp_ms']>(t['closed_at_ms'] or now) for e in ev):
                raise ValueError('Inconsistent events')
        print([tuple(r) for r in db.execute('SELECT status,count(*),sum(realized_pnl) FROM v093_trades GROUP BY status')])


if __name__=='__main__':
    import sys
    migrate(sys.argv[1],json.load(gzip.open(sys.argv[2])))
