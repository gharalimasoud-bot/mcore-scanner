"""Offline v0.982 migration. Preserve admitted entries, sizes and original evidence.
Run only against a copy or a stopped paper ledger with a verified backup.
"""
import json
import sqlite3
import time

from app.trading.half_r_replay import HALF_R_REASON as OLD, rebuild_from
from app.trading.native_execution import HALF_R_REASON, FEE_RATE, sign_of, net_per_unit


def first_touch(rows, arm, until, edge, sign, tick):
    """One adverse tick for executable spread and one tick of fill slippage.
    Discard pre-arm extremes and candles not yet complete at the cutoff.
    """
    cursor = arm
    for start, duration, opening, high, low, close in rows:
        end = start + duration
        if end <= arm or end > until:
            continue
        if start > cursor + 1 and cursor != arm:
            raise ValueError("Gap in replay data")
        if cursor == arm and start > arm + duration:
            raise ValueError("Missing first bar")
        cursor = end
        adverse = (low if sign == 1 else high) if start >= arm else close
        if sign*(adverse-edge) <= tick*1.000001:
            fill = edge-sign*tick
            if start >= arm and sign*(opening-sign*tick-fill) < -tick*.001:
                fill = opening-sign*tick
            return end-1, round(fill, 14), duration
    if not rows or until-cursor > rows[-1][1]:
        raise ValueError("Incomplete price coverage")
    return None


def migrate(path, evidence):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    now = time.time_ns()//1000000
    start = now
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE ob_edge_replay_v982(trade_id TEXT PRIMARY KEY, applied_ms INTEGER, result TEXT, original_json TEXT, replay_json TEXT)")
        trades = db.execute("""SELECT t.*,s.entry AS edge FROM v093_trades t
            LEFT JOIN ob_setups s ON s.ob_id=t.ob_id ORDER BY t.opened_at_ms""").fetchall()
        for row in trades:
            t = dict(row)
            k = t['trade_id']
            updates = json.loads(t['stop_updates_json'])
            arm = next((u for u in updates if u.get('reason') == OLD), None)
            events = [dict(e) for e in db.execute("SELECT * FROM v093_trade_events WHERE trade_id=? ORDER BY timestamp_ms,id",(k,))]
            result = 'unchanged'
            exit_event = None
            if arm:
                stamp, edge = arm['timestamp'], t['edge']
                sign = sign_of(t['direction'])
                assert sign*(edge-t['initial_stop']) > 0 and sign*(t['entry_price']-edge) >= 0
                tp = next((e['timestamp_ms'] for e in events if e['event_type']=='TP1'), None)
                assert bool(tp) == bool(t['target_index'])
                data = evidence[k]
                touch = first_touch(data['bars'], stamp, tp or now, edge, sign, data['tick'])
                # Identical old BE and TP1 stops were coalesced by _tighten.
                # Preserve the TP1 handoff explicitly before replacing the old arm.
                if tp and not any(u['timestamp'] == tp and u['reason'].startswith('native_tp1') for u in updates):
                    handoff = dict(type='STOP_UPDATED', reason='native_tp1_fee_adjusted_entry',
                                   timestamp=tp, stop=arm['stop'], cycle=1, reconstructed=True)
                    updates.append(handoff)
                    updates.sort(key=lambda u: u['timestamp'])
                    db.execute("INSERT INTO v093_trade_events(trade_id,event_type,timestamp_ms,details_json) VALUES(?,?,?,?)",
                               (k,'STOP_UPDATED',tp,json.dumps(handoff)))
                if tp and updates[-1]['stop'] != t['stop_loss']:
                    raise ValueError('TP stop mismatch '+k)
                arm.update(reason=HALF_R_REASON, stop=edge, ob_edge=edge)
                change = db.execute("""UPDATE v093_trade_events SET details_json=?
                    WHERE trade_id=? AND event_type='STOP_UPDATED' AND timestamp_ms=?""",
                    (json.dumps(dict(arm,type='STOP_UPDATED')),k,stamp))
                assert change.rowcount == 1
                result = 'armed'
                if touch:
                    end, price, duration = touch
                    assert end > stamp and not tp, 'Review conflicting TP fills before migration'
                    assert t['status'] in ('ACTIVE','STOPPED OUT')
                    assert not any(e['event_type'] not in ('STOP_LOSS', 'STOP_UPDATED') for e in events if e['timestamp_ms']>stamp)
                    qty = t['initial_quantity']
                    net = qty*net_per_unit(t['entry_price'],price,sign)
                    pnl = net + qty*t['entry_price']*FEE_RATE
                    exit_event = dict(type='STOP_LOSS',timestamp=end,price=price,pnl=pnl,net_pnl=net,
                                      reason=HALF_R_REASON,ob_edge=edge,estimated=True,
                                      model='OB touch replay, one adverse tick',bar_ms=duration,tick=data['tick'])
                    db.execute("DELETE FROM v093_trade_events WHERE trade_id=? AND timestamp_ms>?",(k,stamp))
                    db.execute("INSERT INTO v093_trade_events(trade_id,event_type,timestamp_ms,price,pnl,details_json) VALUES(?,?,?,?,?,?)",
                               (k,'STOP_LOSS',end,price,pnl,json.dumps(exit_event)))
                    db.execute("""UPDATE v093_trades SET status='STOPPED OUT',closed_at_ms=?,remaining_quantity=0,
                        realized_pnl=?,exit_fees=?,capacity_released=0,stop_pending_since_ms=NULL WHERE trade_id=?""",
                        (end,net,qty*price*FEE_RATE,k))
                    db.execute("UPDATE ob_setups SET status='STOPPED OUT',stop_pending_since_ms=NULL WHERE trade_id=?",(k,))
                    db.execute("DELETE FROM dynamic_plans WHERE trade_id=?",(k,))
                    assert not db.execute("""SELECT 1 FROM v093_setup_events WHERE ob_id=? AND timestamp_ms>?
                        AND event_type IN ('DYNAMIC_TARGETS_UPDATED','HYBRID_TARGETS_UPDATED')""",(t['ob_id'],end)).fetchone()
                    updates = [u for u in updates if u['timestamp']<=stamp]
                    start = min(start,end,t['closed_at_ms'] or now)
                    result = 'estimated_exit'
                elif not tp and t['status']!='ACTIVE':
                    raise ValueError('Unresolved prior exit '+k)
                if tp and updates[-1]['stop'] != t['stop_loss']:
                    raise ValueError('Cannot change post-TP1 stop '+k)
                db.execute("UPDATE v093_trades SET stop_updates_json=?,stop_loss=? WHERE trade_id=?",
                           (json.dumps(updates),updates[-1]['stop'],k))
                db.execute("UPDATE ob_setups SET stop_set_at_ms=? WHERE trade_id=?",(updates[-1]['timestamp'],k))
            db.execute("INSERT INTO ob_edge_replay_v982 VALUES(?,?,?,?,?)",
                       (k,now,result,json.dumps(dict(trade=t,events=events)),json.dumps(exit_event)))
        rebuild_from(db,now,start)
        assert not db.execute('PRAGMA foreign_key_check').fetchone()
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        print([tuple(r) for r in db.execute('SELECT result,count(*) FROM ob_edge_replay_v982 GROUP BY result')])
        print([tuple(r) for r in db.execute('SELECT status,count(*),sum(realized_pnl) FROM v093_trades GROUP BY status')])
    db.close()
