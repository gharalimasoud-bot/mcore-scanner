"""One-time offline paper replay. Stop worker and back up DB + lab before applying.
Fixed entries and quantities. Existing fills after TP1 stay intact unless an earlier
confirmed exit supersedes them. No synthetic entries or retroactive capacity reuse.
"""
import argparse
import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from math import isclose

from app.trading.native_execution import (M15, FEE_RATE,
                                           sign_of, net_per_unit, protective_entry)


HALF_R_REASON = "native_half_r_fee_adjusted_entry"  # Historical replay only.


def decide(db, t, events, mark, now):
    start = t['opened_at_ms']
    tp = next((e['timestamp_ms'] for e in events if e['event_type']=='TP1'), None)
    end = tp or t['closed_at_ms'] or now
    if not mark or mark['first'] != start or t['cycle_number'] != 1 or t['recovery_activated_at_ms']:
        return 'skip_coverage', None
    if bool(tp) != bool(t['target_index']):
        return 'skip_ledger', None
    sign = sign_of(t['direction'])
    entry, qty = t['entry_price'], t['initial_quantity']
    def net(price):
        return qty * net_per_unit(entry, price, sign)
    risk = -net(t['initial_stop'])
    recorded = next((json.loads(e['details_json']).get('risk') for e in events
                     if e['event_type']=='INITIAL_STOP_SET'), None)
    if not recorded or risk<=0 or not isclose(recorded,risk,rel_tol=1e-8):
        return 'skip_risk', None
    if mark['high'] < risk/2:
        return 'below_threshold', None
    candles = db.execute("""SELECT timestamp,open,high,low,close FROM candles
        WHERE symbol=? AND interval='15m' AND timestamp BETWEEN ? AND ? ORDER BY timestamp""",
        (t['symbol'], start//M15*M15-96*M15, end//M15*M15)).fetchall()
    history = [c for c in candles if c[0]+M15<=start]
    if len(history)<20:
        return 'skip_precision', None
    step = Decimal(1).scaleb(min(Decimal(str(x)).normalize().as_tuple().exponent
                                for c in history for x in tuple(c)[1:]))
    stop = protective_entry(entry,sign,str(step))
    bars = {c[0]:c for c in candles}
    armed = None
    for ts in range(start//M15*M15, end//M15*M15, M15):
        if ts not in bars:
            return 'skip_gap', None
        _,_,high,low,close = bars[ts]
        # One adverse tick for unknown historical spread. Avoid pre-entry extremes.
        best = close if ts<start else (high if sign==1 else low)
        executable = float(Decimal(str(best))-sign*step)
        if armed is None and net(executable)>=risk/2 and sign*(executable-stop)>0:
            armed = dict(type='STOP_UPDATED', reason=HALF_R_REASON, timestamp=ts+M15-1,
                         stop=stop, cycle=1, estimated=True, source_bar_ms=ts,
                         inferred_tick=str(step), threshold=risk/2)
        if armed and sign*(close-stop)<0:
            stamp = ts+M15
            if end-stamp<15000:
                if tp:
                    return 'skip_ambiguous', None
                break
            if stamp not in bars:
                return 'skip_exit_quote', None
            price = float(Decimal(str(bars[stamp][1]))-sign*step)
            return 'exit', (armed, dict(type='STOP_LOSS', timestamp=stamp, price=price,
                estimated=True, model='half_R_next_open_adverse_tick', net_pnl=net(price),
                pnl=qty*(sign*(price-entry)-FEE_RATE*price),
                confirmation_15m=dict(confirmed_at_ms=stamp, candle_close=close, stop=stop)))
    if armed:
        return 'armed', (armed,None)
    return 'no_confirmed_trigger', None


def write_plan(db,t,events,plan):
    arm,exit_event = plan
    key = t['trade_id']
    updates = json.loads(t['stop_updates_json'])
    assert all(u["timestamp"] != arm["timestamp"] for u in updates)
    updates = [u for u in updates if not exit_event or u['timestamp']<arm['timestamp']]
    updates.append(arm)
    updates.sort(key=lambda u:u['timestamp'])
    if exit_event:
        # Keep the original target list in force at the simulated exit.
        stamp = exit_event['timestamp']
        plans = db.execute("""SELECT details_json FROM v093_setup_events WHERE ob_id=?
            AND timestamp_ms<=? AND event_type IN ('TRADE_ACTIVATED','DYNAMIC_TARGETS_UPDATED',
            'HYBRID_TARGETS_UPDATED') ORDER BY id DESC""",(t['ob_id'],stamp))
        prices = next(d['targets'] for d in (json.loads(x[0]) for x in plans) if d.get('trade_id')==key)
        db.execute("""DELETE FROM v093_trade_events WHERE trade_id=? AND timestamp_ms>=?""",
                   (key,arm['timestamp']))
        db.execute("""UPDATE v093_trades SET status='STOPPED OUT',closed_at_ms=?,remaining_quantity=0,
            target_index=0,capacity_released=0,realized_pnl=?,exit_fees=?,targets_json=?,
            stop_pending_since_ms=NULL WHERE trade_id=?""",
            (stamp,exit_event['net_pnl'],t['initial_quantity']*exit_event['price']*FEE_RATE,json.dumps(prices),key))
        db.execute("""UPDATE ob_setups SET status='STOPPED OUT',targets_json=?,
            stop_pending_since_ms=NULL WHERE trade_id=?""",(json.dumps(prices),key))
        db.execute("""DELETE FROM v093_setup_events WHERE ob_id=? AND timestamp_ms>?
            AND event_type IN ('DYNAMIC_TARGETS_UPDATED','HYBRID_TARGETS_UPDATED')
            AND json_extract(details_json,'$.trade_id')=?""",(t['ob_id'],stamp,key))
        db.execute("DELETE FROM dynamic_plans WHERE trade_id=?",(key,))
    db.execute("UPDATE v093_trades SET stop_loss=?,stop_updates_json=? WHERE trade_id=?",
               (updates[-1]['stop'],json.dumps(updates),key))
    db.execute("UPDATE ob_setups SET stop_set_at_ms=? WHERE trade_id=?",(updates[-1]['timestamp'],key))
    for event in (arm,exit_event):
        if event:
            db.execute("""INSERT INTO v093_trade_events(trade_id,event_type,timestamp_ms,price,pnl,details_json)
                VALUES(?,?,?,?,?,?)""",(key,event['type'],event['timestamp'],event.get('price'),
                                       event.get('pnl'),json.dumps(event)))
    if exit_event:
        total = db.execute('SELECT sum(pnl) FROM v093_trade_events WHERE trade_id=?',(key,)).fetchone()[0]
        assert isclose(total-t['entry_price']*t['initial_quantity']*FEE_RATE,exit_event['net_pnl'],abs_tol=1e-8)


def rebuild_snapshots(db, now):
    """Preserve IDs and pre-change buckets. Sample completed UTC hours at their end."""
    hour = 3600000
    current = now//hour*hour
    db.execute("CREATE TABLE half_r_original_snapshots AS SELECT * FROM v093_equity_snapshots")
    start = db.execute("""SELECT min(closed_at_ms) FROM v093_trades
        WHERE trade_id IN (SELECT trade_id FROM half_r_replay_v1 WHERE result='exit')""").fetchone()[0]
    if start is None:
        return
    rebuild_from(db, now, start)


def rebuild_from(db, now, start):
    hour = 3600000
    current = now//hour*hour
    ledger = []
    for t in db.execute("SELECT * FROM v093_trades"):
        fills = list(db.execute("""SELECT timestamp_ms,pnl,details_json,event_type
            FROM v093_trade_events WHERE trade_id=? AND pnl IS NOT NULL ORDER BY timestamp_ms,id""",
            (t['trade_id'],)))
        fee = t['initial_quantity']*t['entry_price']*FEE_RATE
        if not isclose(sum(x[1] for x in fills)-fee,t['realized_pnl'],abs_tol=1e-7):
            raise ValueError('Unreconciled ledger '+t['symbol'])
        ledger.append((t,fee,fills))
    changed = 0
    for snap in db.execute("SELECT * FROM v093_equity_snapshots WHERE timestamp_ms>=? ORDER BY timestamp_ms",
                           (start//hour*hour,)).fetchall():
        bucket = snap['timestamp_ms']
        end = min(now+1,bucket+hour)
        realized = floating = 0.
        for t,fee,fills in ledger:
            if t['opened_at_ms']>=end:
                continue
            realized -= fee
            qty = t['initial_quantity']
            for stamp,pnl,raw,kind in fills:
                if stamp>=end:
                    break
                realized += pnl
                qty = (t['initial_quantity']-json.loads(raw)['closed_quantity']
                       if kind.startswith('TP') else 0.)
            if qty<=1e-10:
                continue
            sign = sign_of(t['direction'])
            if bucket==current:
                quote = db.execute('SELECT bid,ask FROM market_tickers WHERE symbol=?',(t['symbol'],)).fetchone()
                price = quote[0 if sign==1 else 1]
            else:
                row = db.execute("""SELECT close FROM candles
                    WHERE symbol=? AND interval='15m' AND timestamp=?""",(t['symbol'],end-M15)).fetchone()
                if not row:
                    raise ValueError('Missing mark '+t['symbol']+' '+str(end))
                price = row[0]
            floating += qty*((price-t['entry_price'])*sign-price*FEE_RATE)
        initial = snap['initial_equity_usd']
        equity = initial+realized+floating
        db.execute("""UPDATE v093_equity_snapshots SET equity_usd=?,realized_pnl_usd=?,
            unrealized_pnl_usd=?,change_percent=? WHERE id=?""",
            (equity,realized,floating,(equity/initial-1)*100,snap['id']))
        changed += 1
    db.execute("""INSERT OR REPLACE INTO trading_meta(key,value) VALUES('reconstructed_equity_through_ms',?)""",
               (str(current-hour),))
    print("Rebuilt hourly points",changed)


def replay(path,lab,apply=False):
    marks=json.loads(lab.read_text())
    db=sqlite3.connect(path.resolve(strict=True))
    db.row_factory=sqlite3.Row
    now=time.time_ns()//1000000
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""CREATE TABLE IF NOT EXISTS half_r_replay_v1(trade_id TEXT PRIMARY KEY,
            applied_ms INTEGER, result TEXT, original_json TEXT, replay_json TEXT)""")
        if db.execute('SELECT 1 FROM half_r_replay_v1 LIMIT 1').fetchone():
            raise ValueError('Replay already applied')
        for row in db.execute('SELECT * FROM v093_trades ORDER BY opened_at_ms').fetchall():
            t=dict(row)
            k=t['trade_id']
            events=[dict(x) for x in db.execute('SELECT * FROM v093_trade_events WHERE trade_id=? ORDER BY timestamp_ms,id',(k,))]
            result,plan=decide(db,t,events,marks.get(k),now)
            print(t['symbol'],result,round(plan[1]['net_pnl'],4) if plan and plan[1] else '')
            archive=dict(trade=t,events=events,lab=marks.get(k))
            archive['setup_events']=[dict(x) for x in db.execute(
                "SELECT * FROM v093_setup_events WHERE ob_id=?",(t['ob_id'],))]
            for table in ('dynamic_plans','ob_setups'):
                archive[table]=[dict(x) for x in db.execute('SELECT * FROM '+table+' WHERE trade_id=?',(k,))]
            db.execute('INSERT INTO half_r_replay_v1 VALUES(?,?,?,?,?)',
                       (k,now,result,json.dumps(archive),json.dumps(plan)))
            if plan:
                write_plan(db,t,events,plan)
        rebuild_snapshots(db,now)
        assert not db.execute('PRAGMA foreign_key_check').fetchone()
        if not apply:
            db.rollback()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database',type=Path)
    parser.add_argument('lab',type=Path)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    replay(args.database,args.lab,args.apply)
