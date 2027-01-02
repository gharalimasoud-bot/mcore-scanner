"""Recompute the initial routing choice on actual archived Demo bid/ask pairs.

Never reconstruct missing queue, retry quote or fill evidence from OHLC.
These checks do not contribute any entries, positions or funds to Live.
"""
from account import number
from router import route,demo


def examine(row,ticks):
    start,symbol,b,a,actual,limit,reason,side,edge,expiry,filled,px,*bounds=row
    tick=number(ticks[symbol])
    mode,initial=route(side,tick,b,a)
    long=side=='LONG'
    sign=1 if long else -1
    resting=number(demo.inside(b,a,tick,long))
    if limit is None or resting!=number(limit):return 'mismatch'
    if reason!='filled' or not filled or px is None:return 'incomplete'
    price=number(px)
    if mode=='taker':
        return 'direct' if actual=='taker' and filled==start and price==initial else 'mismatch'
    if actual=='maker':
        return 'passive' if price==initial and start<filled<expiry else 'mismatch'
    # The retry book is absent. Only the time, OB edge and price bounds can be tested.
    if (actual=='taker' and 0<=filled-start<=15000 and start//900000==filled//900000
        and filled<expiry and sign*(price-number(bounds[0] if bounds else edge))>0):
        return 'retry_bounds'
    return 'mismatch'


def analyze(db,ticks):
    counts=dict(direct=0,passive=0,retry_bounds=0,incomplete=0,mismatch=0)
    rows=db.execute("""SELECT r.ts,a.symbol,r.bid,r.ask,r.route,m.limit_price,e.reason,
      ob.direction,ob.entry,ob.expires_at_ms,a.fill_ms,tr.entry_price,CASE WHEN ob.direction='LONG' THEN ob.ob_low ELSE ob.ob_high END
      FROM demo_routes r JOIN demo_attempts a USING(ob_id,ts) JOIN demo_evidence e USING(ob_id,ts)
      LEFT JOIN demo_match m ON m.attempt=a.rowid LEFT JOIN ob_setups ob USING(ob_id)
      LEFT JOIN v093_trades tr ON tr.ob_id=r.ob_id AND tr.opened_at_ms=a.fill_ms
      ORDER BY r.ts DESC LIMIT 256""").fetchall()
    for row in rows:
        try:counts[examine(row,ticks)]+=1
        except (ArithmeticError,KeyError,ValueError,TypeError):
            counts['incomplete']+=1
    return counts
