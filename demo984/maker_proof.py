"""Passive TP evidence. Only the book worker calls advance/review. Never wait for a print."""
from decimal import Decimal as D
import json
from app import maker_feed as feed

# Immutable snapshots published by the book worker; volumes in underlying units.
history={}
prior_tp={}
GRACE=5000
review_floor=0
ZERO=D(0)


def volumes(symbol,sign,target,start,end,visible,mult,deadline=None,*,background=False):
    same=through=ZERO
    rows=feed.prints.get(symbol,())
    if background and symbol in feed.exit_tape:
        rows=tuple(feed.exit_tape[symbol])
        # Reconnect snapshots may replay old IDs. Deduplicate independently
        # of the short feed used for entry.
        rows={x['v']:x for x in reversed(rows) if start<x['t']<=end}.values()
    for x in rows:
        if not start<x['t']<=end or x['ibm'] is not (sign<0):
            continue
        if deadline is not None and x.get('received',0)>deadline:
            continue
        diff=(D(str(x['p']))-target)*sign
        if diff<0:continue
        q=D(str(x['q']))*mult
        if not q.is_finite() or q<=0:continue
        if diff>0:through+=q
        elif visible is not None and x['t']>visible:same+=q
    return same,through


def advance(rows,orders,specs,cutoff,db=None):
    global history,prior_tp
    watermarks={}
    fresh={}
    first={}
    for key,i,sym,side,target,posted in rows:
        first.setdefault(key,i)
        order=orders.get((key,i))
        if not order or sym not in specs:continue
        tick=D(str(target))
        sign=1 if side=='LONG' else -1
        spec=specs[sym]
        ident=(key,i,posted,target,order[2])
        ahead=order[3]
        visible=order[2] if ahead is not None else None
        old=history.get(ident)
        start=order[2]
        same=through=ZERO
        if old:
            start,same,through,visible,ahead=old
        # An initially off-screen level can become observable. Never assume zero
        # ahead when the target still lies beyond displayed depth.
        if ahead is None:
            for frame in feed.depths.get(sym,()):
                ts=int(frame['t'])
                if not order[2]<ts<=cutoff or ts<=start:continue
                levels=frame['a' if sign==1 else 'b']
                if not levels or sign*(D(str(levels[-1][0]))-tick)<0:continue
                if sign*(D(str(frame['b' if sign==1 else 'a'][0][0]))-tick)>=0:continue
                ahead=sum((D(str(q))*spec.mult for p,q in levels if D(str(p))==tick),ZERO)
                visible=ts
                break
        # Only the first outstanding TP can accumulate historical volume.
        # A later rung cannot reuse volume assigned to an earlier execution.
        end=cutoff-GRACE-1000
        if first[key]==i:
            # A stop amendment is not a fill. Cache the prior TP timestamp
            # once per rung here rather than changing the live quote query.
            if not i:
                watermarks[key,i]=0
            elif (key,i) in prior_tp:
                watermarks[key,i]=prior_tp[key,i]
            elif db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='v093_trade_events'").fetchone():
                last=db.execute("SELECT max(timestamp_ms) FROM v093_trade_events WHERE trade_id=? AND event_type GLOB 'TP[0-9]*'",(key,)).fetchone()[0]
                if last is not None:watermarks[key,i]=last
            if (key,i) in watermarks:start=max(start,watermarks[key,i])
        if (key,i) in watermarks and end>start:
            a,b=volumes(sym,sign,tick,start,end,visible,spec.mult,background=True)
            same+=a
            through+=b
            start=end
        fresh[ident]=(start,same,through,visible,ahead)
    history=fresh
    prior_tp=watermarks


def classify(info,qty,stamp,deadline=None):
    ahead=info['ahead']
    a,b=volumes(info['symbol'],info['sign'],D(info['target']),info['start'],stamp,
                 info['visible'],D(info['mult']),deadline,background=deadline is not None)
    same=D(info['same'])+a
    through=D(info['through'])+b
    usable=through+(max(ZERO,same-D(ahead)) if ahead is not None else ZERO)
    step=D(info['step'])
    maker=min(qty,float(usable//step*step))
    if maker>=qty:reason='passive_volume_confirmed'
    elif maker:reason='partial_passive_volume'
    elif ahead is None:reason='depth_unknown_no_trade_through'
    elif same and same<=D(ahead):reason='queue_ahead_not_cleared'
    elif usable:reason='below_lot_step'
    else:reason='no_qualifying_trade'
    return maker,reason,str(same),str(through)


def estimate(trade,idx,order,sign,price,stamp,qty,spec):
    if not order:return 0.,dict(fee_reason='no_passive_queue')
    if not spec:return 0.,dict(fee_reason='instrument_unavailable')
    if order[0]!=price:return 0.,dict(fee_reason='target_replaced')
    prior=prior_tp.get((trade.trade_id,idx),getattr(trade,'exit_watermark',0))
    floor=max(order[2],prior,getattr(trade,'current_tp_stamp',0))
    if floor>=stamp:return 0.,dict(fee_reason='no_new_execution_window')
    start,same,through,visible,ahead=history.get(
        (trade.trade_id,idx,order[1],price,order[2]),
        (order[2],ZERO,ZERO,order[2] if order[3] is not None else None,order[3]))
    if not floor<=start<=stamp:
        start,same,through=floor,ZERO,ZERO
    info=dict(symbol=trade.symbol,sign=sign,target=str(price),start=start,
              visible=visible,ahead=str(ahead) if ahead is not None else None,
              same=str(same),through=str(through),mult=str(spec.mult),step=str(spec.step))
    maker,reason,a,b=classify(info,qty,stamp)
    return maker,dict(fee_reason=reason,queue_proof=info,same_volume=a,through_volume=b,
                      fee_review='pending' if maker<qty else 'complete')


def review(db,clock,maker_rate,taker_rate):
    """Reprice fees only, never change a fill, SL, target index or closed quantity."""
    global review_floor
    keep=set()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v093_trade_events'").fetchone():return keep
    top=db.execute('SELECT coalesce(max(id),0) FROM v093_trade_events').fetchone()[0]
    if top<review_floor:review_floor=0
    rows=db.execute("""SELECT id,trade_id,timestamp_ms,price,details_json FROM v093_trade_events
        WHERE id>? AND id<=? AND event_type GLOB 'TP[0-9]*'
        AND details_json LIKE '%"fee_review"%pending%' ORDER BY id""",(review_floor,top)).fetchall()
    # Advance only past committed work. Re-read finalizations after commit,
    # including after a busy writer, restart, or burst of non-TP events.
    review_floor=rows[0][0]-1 if rows else top
    for eid,key,stamp,px,raw in rows:
        e=json.loads(raw)
        if e.get('fee_review')!='pending':continue
        info=e['queue_proof']
        if clock<stamp+GRACE:
            keep.add(info['symbol'])
            continue
        qty=e['fill_quantity']
        maker,reason,a,b=classify(info,qty,stamp,stamp+GRACE)
        old=e['maker_qty']
        maker=max(old,maker)
        delta=(maker-old)*px*(taker_rate-maker_rate)
        if maker>old:
            taker=qty-maker
            e.update(original_fee_reason=e['fee_reason'],fee_reason=reason,
                     maker_qty=maker,taker_qty=taker,maker_fee=maker*px*maker_rate,
                     taker_fee=taker*px*taker_rate,pnl=e['pnl']+delta,
                     liquidity='mixed' if taker else 'maker',same_volume=a,through_volume=b)
        e.update(fee_review='complete',fee_credit=delta,reviewed_ms=clock)
        db.execute('PRAGMA busy_timeout=0')
        cur=db.execute('UPDATE v093_trade_events SET details_json=?,pnl=pnl+? WHERE id=? AND details_json=?',
                       (json.dumps(e,separators=(',',':')),delta,eid,raw))
        if cur.rowcount and delta:
            if db.execute('UPDATE v093_trades SET realized_pnl=realized_pnl+?,exit_fees=exit_fees-? WHERE trade_id=?',
                          (delta,delta,key)).rowcount!=1:raise ValueError('missing fee ledger')
            db.execute("""UPDATE v093_trade_events SET details_json=json_set(details_json,'$.net_pnl',
                json_extract(details_json,'$.net_pnl')+?) WHERE trade_id=? AND id>?
                AND json_type(details_json,'$.net_pnl') IN ('real','integer')""",(delta,key,eid))
    return keep
