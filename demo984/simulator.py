"""Public data only. SQLite tables belong exclusively to the demo process."""
import asyncio, json, math, time
from decimal import Decimal
from app.trading.demo_sizing import Instrument
from app.core.database import get_db
import httpx
from app import maker_feed as feed, maker_proof

# Published VIP 0 futures schedule, not the user's account rate.
MAKER=0.0002
TAKER=0.0008
specs={}
books={}
tapes={}
health={'funding_check_ms':0,'spec_ms':0,'incomplete':True}
now=lambda:time.time_ns()//1000000

def init():
    with get_db() as db:
        init_exits(db)
        db.executescript("""
        CREATE TABLE IF NOT EXISTS demo_funding(
          trade_id TEXT, settlement TEXT, ts INTEGER, qty REAL, mark REAL,
          rate REAL, cash REAL, PRIMARY KEY(trade_id,settlement));
        CREATE UNIQUE INDEX IF NOT EXISTS demo_funding_time ON demo_funding(trade_id,ts);
        CREATE TABLE IF NOT EXISTS demo_attempts(ob_id TEXT,ts INTEGER,symbol TEXT,spread REAL,lag INTEGER,
          ahead REAL,cursor INTEGER,volume REAL DEFAULT 0,requested REAL,filled REAL,fill_ms INTEGER);
        CREATE INDEX IF NOT EXISTS demo_attempt_key ON demo_attempts(ob_id,ts);
        CREATE TABLE IF NOT EXISTS demo_orders(
          ob_id TEXT PRIMARY KEY, ts INTEGER, price REAL, state TEXT);
        CREATE TABLE IF NOT EXISTS demo_match(
          attempt INTEGER PRIMARY KEY, limit_price REAL NOT NULL, queued_ms INTEGER, initial_ahead TEXT,
          remaining_ahead TEXT, through_ms INTEGER, through_qty TEXT, confirm_ms INTEGER,
          confirm_bid REAL, confirm_ask REAL);
        CREATE TABLE IF NOT EXISTS demo_seen_prints(
          attempt INTEGER, ts INTEGER, token TEXT, PRIMARY KEY(attempt,ts,token)) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS demo_clear_prints AFTER UPDATE OF state ON demo_orders
        WHEN NEW.state!='pending'
        BEGIN
          DELETE FROM demo_seen_prints WHERE attempt IN
            (SELECT rowid FROM demo_attempts WHERE ob_id=NEW.ob_id AND ts=NEW.ts);
        END;
        CREATE TABLE IF NOT EXISTS demo_routes(
          ob_id TEXT, ts INTEGER, bid REAL, ask REAL, route TEXT, PRIMARY KEY(ob_id,ts));
        CREATE TABLE IF NOT EXISTS demo_checks(symbol TEXT PRIMARY KEY, through_ms INTEGER);
        CREATE TABLE IF NOT EXISTS demo_evidence(
          ob_id TEXT, ts INTEGER, eligible_ms INTEGER, source TEXT, reason TEXT,
          PRIMARY KEY(ob_id,ts));
        CREATE TRIGGER IF NOT EXISTS demo_result AFTER UPDATE OF state ON demo_orders
        WHEN NEW.state NOT IN ('pending','candidate')
        BEGIN
          UPDATE demo_evidence SET reason=CASE
            WHEN NEW.state='expired' AND reason='awaiting depth' THEN 'expired without eligible depth'
            WHEN NEW.state='expired' THEN 'expired: ' || reason
            ELSE NEW.state END
            WHERE ob_id=NEW.ob_id AND ts=NEW.ts;
        END;
        UPDATE demo_orders SET state='restart_cancel' WHERE state IN ('pending','candidate');
        """)

def eligible_depth(symbol,eligible,t):
    frames=feed.depths.get(symbol,())
    rest=books.get(symbol)
    choices=[(x,'WS') for x in frames]
    if rest:choices.append((rest,'REST'))
    usable=[(x,src) for x,src in choices if eligible<=int(x['t'])<=t and t-int(x['t'])<=5000]
    if not usable:return None
    return min(usable,key=lambda pair:int(pair[0]['t']))


def record_depth(db,key,start,limit,long,row,s,frame):
    depth,source=frame
    sign=1 if long else -1
    levels=depth['b' if long else 'a']
    if not depth['a'] or not depth['b'] or sign*(float(depth['a' if long else 'b'][0][0])-limit)<=0:
        if db.execute("UPDATE demo_routes SET route='cancelled' WHERE ob_id=? AND ts=?",(key,start)).rowcount:
            db.execute("update demo_evidence set reason='post-only blocked; awaiting fallback' where ob_id=? and ts=?",(key,start))
            return None
        db.execute("update demo_orders set state='post_only' where ob_id=?",(key,))
        return None
    if sign*(limit-float(levels[-1][0]))<0:
        db.execute("update demo_evidence set reason='limit outside depth' where ob_id=? and ts=?",(key,start))
        return None
    # Better levels are not orders in our FIFO queue. A same-price trade
    # consumes displayed size, but does not by itself prove our execution.
    ahead=sum((Decimal(str(q))*s.mult for px,q in levels if Decimal(str(px))==Decimal(str(limit))),Decimal(0))
    cursor=int(depth['t'])
    db.execute("update demo_evidence set source=?,reason='no eligible prints observed' where ob_id=? and ts=?",
               (source,key,start))
    db.execute('update demo_attempts set ahead=?,cursor=? where rowid=?',(float(ahead),cursor,row))
    db.execute('update demo_match set queued_ms=?,initial_ahead=?,remaining_ahead=? where attempt=?',
               (cursor,str(ahead),str(ahead),row))
    return cursor


def prime_depth(db,cutoff):
    # Existing off-loop watcher only. No synthetic BBO, tape processing or fills.
    import sqlite3
    rows=db.execute('''SELECT o.ob_id,o.ts,o.price,s.symbol,s.direction,a.rowid,e.eligible_ms
        FROM demo_orders o JOIN ob_setups s ON s.ob_id=o.ob_id
        JOIN demo_attempts a ON a.ob_id=o.ob_id AND a.ts=o.ts
        JOIN demo_evidence e ON e.ob_id=o.ob_id AND e.ts=o.ts
        WHERE o.state='pending' AND NOT EXISTS(SELECT 1 FROM demo_routes r WHERE r.ob_id=o.ob_id AND r.ts=o.ts AND r.route='cancelled') AND a.ahead IS NULL AND s.status='WAITING_1M_RETEST'
          AND s.retest_confirmed_at_ms IS NOT NULL AND s.expires_at_ms>?
          AND s.native_confirmation_cursor_ms=? AND o.ts BETWEEN ? AND ?''',
        (cutoff,cutoff//900000*900000-900000,max(cutoff-15000,cutoff//900000*900000),cutoff)).fetchall()
    for key,start,limit,symbol,direction,row,eligible in rows:
        spec=specs.get(symbol)
        frame=eligible_depth(symbol,eligible,cutoff)
        if not spec or not frame:
            continue
        try:
            db.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as exc:
            if 'locked' in str(exc):
                return
            raise
        # The quote worker may have consumed, replaced or cancelled the order.
        with db:
            if db.execute('''SELECT 1 FROM demo_orders o JOIN demo_attempts a
                 ON o.ob_id=a.ob_id AND o.ts=a.ts WHERE a.rowid=? AND o.state='pending'
                 AND o.ts=? AND a.ahead IS NULL''',(row,start)).fetchone():
                if record_depth(db,key,start,limit,direction=='LONG',row,spec,frame) is not None:
                    db.execute("update demo_evidence set reason='queued; no subsequent quote' where ob_id=? and ts=?",(key,start))


def unseen_prints(db,row,symbol,queued,t):
    # A timestamp high-water mark loses late packets and split WS batches.
    # Pin each millisecond to one source. REST has no IDs, so consume its
    # entire first snapshot at that timestamp once, never an overlapping copy.
    live=feed.prints.get(symbol,())
    rest=tapes.get(symbol,())
    if not live and not rest:return []
    seen={}
    for ts,token in db.execute("SELECT ts,token FROM demo_seen_prints WHERE attempt=? AND ts>=?",(row,t-5000)):
        seen.setdefault(ts,set()).add(token)
    result=[]
    tokens=[]
    for x in live:
        ts=int(x['t'])
        if not (queued<ts<=t and t-ts<=5000):continue
        ids=seen.setdefault(ts,set())
        token='W'+str(x['v'])
        if 'R' in ids or token in ids:continue
        ids.add(token)
        tokens.append((row,ts,token))
        result.append(x)
    rest_times=set()
    for x in rest:
        ts=int(x['t'])
        if not (queued<ts<=t and t-ts<=5000) or ts in seen:continue
        rest_times.add(ts)
        result.append(x)
    tokens.extend((row,ts,'R') for ts in rest_times)
    if tokens:
        db.executemany("INSERT INTO demo_seen_prints VALUES(?,?,?)",tokens)
    return sorted(result,key=lambda x:int(x['t']))


def inside(bid,ask,tick,long):
    b,a=Decimal(str(bid)),Decimal(str(ask))
    return float(max(b,a-tick) if long else min(a,b+tick))


def hybrid(db,setup,quote,book):
    key=setup['ob_id']
    bid,ask,t,_=book
    long=setup['direction']=='LONG'
    spec=specs.get(setup['symbol'])
    tick=getattr(spec,'tick',None)
    if tick is None:
        return pending(db,setup,quote,book)
    if quote is not None:
        pending(db,setup,quote,book)
        if not 0<bid<ask:return None
        limit=inside(bid,ask,tick,long)
        db.execute("INSERT INTO demo_routes VALUES(?,?,?,?,'maker')",(key,t,bid,ask))
        db.execute("UPDATE demo_orders SET price=? WHERE ob_id=? AND ts=?",(limit,key,t))
        db.execute("UPDATE demo_match SET limit_price=? WHERE attempt=(SELECT max(rowid) FROM demo_attempts WHERE ob_id=? AND ts=?)",(limit,key,t))
        if Decimal(str(ask))-Decimal(str(bid))>tick:return None
    r=db.execute("""SELECT r.ts,r.bid,r.ask,r.route FROM demo_routes r JOIN demo_orders o USING(ob_id,ts)
                    WHERE r.ob_id=? AND o.state='pending'""",(key,)).fetchone()
    if not r:return pending(db,setup,None,book)
    start,b,a,route=r
    if quote is None:
        if route!='cancelled' or t-start>15000 or t>=setup['expires_at_ms'] or t//900000!=start//900000:
            fill=pending(db,setup,None,book)
            if fill is not None:return fill
        # First subsequent quote: prefer a proven maker fill, otherwise IOC.
    if (not 0<bid<ask or not 0<=t-start<=15000 or t>=setup['expires_at_ms'] or
        t//900000!=start//900000 or setup.get('native_confirmation_cursor_ms')!=t//900000*900000-900000):
        return None
    price=ask if long else bid
    sign=1 if long else -1
    if sign*(price-setup['entry'])<=0:
        # Only a confirmed maker cancellation can reuse the original crossing.
        # record_depth can cancel during pending() above, so refresh the route.
        edge=setup.get('ob_low' if long else 'ob_high')
        if (edge is None or sign*(price-edge)<=0 or sign*((a if long else b)-setup['entry'])<=0
            or not db.execute("SELECT 1 FROM demo_routes WHERE ob_id=? AND ts=? AND route='cancelled'",(key,start)).fetchone()):
            return None
    if not db.execute("UPDATE demo_orders SET state='candidate' WHERE ob_id=? AND ts=? AND state='pending'",(key,start)).rowcount:
        return None
    db.execute("UPDATE demo_routes SET route='taker' WHERE ob_id=? AND ts=?",(key,start))
    return price


def entry_rate(db,key):
    r=db.execute("SELECT route FROM demo_routes JOIN demo_orders USING(ob_id,ts) WHERE ob_id=?",(key,)).fetchone()
    return TAKER if r and r[0]=='taker' else MAKER


def pending(db,setup,quote,book):
    key=setup['ob_id']
    def note(reason):
        db.execute('update demo_evidence set reason=? where ob_id=? and ts=? and reason<>?',
                   (reason,key,start,reason))
    bid,ask,t,received=book
    long=setup['direction']=='LONG'
    symbol=setup.get('symbol')
    r=db.execute("select ts,price from demo_orders where ob_id=? and state='pending'",(key,)).fetchone()
    if r is None:
        if quote is not None and 0<bid<ask:
            limit=bid if long else ask
            db.execute("insert or replace into demo_orders values(?,?,?,'pending')",(key,t,limit))
            db.execute("insert into demo_attempts(ob_id,ts,symbol,spread,lag) values(?,?,?,?,?)",
                       (key,t,symbol,ask-bid,max(0,received-t)))
            db.execute("insert into demo_match(attempt,limit_price) values(last_insert_rowid(),?)",(limit,))
            # Feed lag plus estimated outbound time; freeze once at submission.
            rtt=feed.status.get('stream_rtt_ms',0) if 0<=received-feed.status.get('sample_ms',0)<20000 else health.get('rtt_ms',0)
            delay=max(350,received-t+max(0,rtt)//2)
            db.execute("insert into demo_evidence values(?,?,?,NULL,'awaiting depth')",(key,t,t+delay))
        return None
    start,limit=r
    if t-start>15000 or t>=setup['expires_at_ms'] or t//900000!=start//900000:
        db.execute("update demo_orders set state='expired' where ob_id=?",(key,))
        return None
    if symbol not in specs or setup.get('native_confirmation_cursor_ms')!=t//900000*900000-900000:
        note('missing instrument' if symbol not in specs else 'confirmation window changed')
        return None
    info=db.execute("select a.rowid,a.ahead,a.cursor,e.reason from demo_attempts a join demo_evidence e using(ob_id,ts) where a.ob_id=? and a.ts=? order by a.rowid desc limit 1",(key,start)).fetchone()
    if not info:return None
    row,ahead,cursor,reason=info
    s=specs[symbol]
    sign=1 if long else -1
    if ahead is None:
        eligible=db.execute("select eligible_ms from demo_evidence where ob_id=? and ts=?",(key,start)).fetchone()
        if not eligible:return None
        frame=eligible_depth(symbol,eligible[0],t)
        if not frame:return None
        cursor=record_depth(db,key,start,limit,long,row,s,frame)
        if cursor is None:return None
    if cursor>t:return None
    if reason=='queued; no subsequent quote':
        db.execute("""UPDATE demo_evidence SET reason='no eligible prints observed'
            WHERE ob_id=? AND ts=? AND reason='queued; no subsequent quote'""",(key,start))
    match=db.execute('select remaining_ahead,through_ms,through_qty,queued_ms from demo_match where attempt=?',(row,)).fetchone()
    if not match or match[0] is None:return None
    ahead=Decimal(match[0])
    last=match[1]
    through=Decimal(match[2] or '0')
    prints=unseen_prints(db,row,symbol,match[3],t)
    for x in prints:
        if x.get('ibm') is not long:continue
        px,q=Decimal(str(x['p'])),Decimal(str(x['q']))*s.mult
        if not px.is_finite() or not q.is_finite() or min(px,q)<=0:continue
        delta=sign*(px-Decimal(str(limit)))
        if delta==0:
            ahead=max(Decimal(0),ahead-q)
        elif delta<0:
            # Trades strictly beyond the resting price already crossed that
            # price level. Never deduct its original queue from this volume.
            ahead=Decimal(0)
            last=max(last or 0,int(x['t']))
            through+=q
    if prints:
        if last is None:note('no trade through limit')
        db.execute('update demo_attempts set cursor=?,volume=? where rowid=?',(max(cursor,int(prints[-1]['t'])),float(through),row))
        db.execute('update demo_match set remaining_ahead=?,through_ms=?,through_qty=? where attempt=?',
                   (str(ahead),last,str(through),row))
    if last is not None:
        note('below lot step' if through<s.step else 'no fresh opposite quote')
    if last is not None and 0<=t-last<=5000 and through>=s.step and (0<bid<ask) and (ask<limit if long else bid>limit):
        db.execute('update demo_match set confirm_ms=?,confirm_bid=?,confirm_ask=? where attempt=?',(t,bid,ask,row))
        db.execute("update demo_orders set state='candidate' where ob_id=?",(key,))
        return limit
    return None

def size(symbol,price,equity,db=None,key=None):
    if symbol not in specs or not 0<=now()-health['spec_ms']<1800000:return None
    p=Decimal(str(price))
    s=specs[symbol]
    qty,error=s.size(Decimal(str(equity)),p)
    if error:return None
    if db is not None:
        if entry_rate(db,key)==TAKER:
            db.execute("UPDATE demo_attempts SET requested=?,filled=? WHERE rowid=(SELECT a.rowid FROM demo_attempts a JOIN demo_orders o USING(ob_id,ts) WHERE o.ob_id=? AND o.state='candidate')",(float(qty),float(qty),key))
            return float(qty*p/5)
        r=db.execute("select a.rowid,m.through_qty from demo_attempts a join demo_match m on m.attempt=a.rowid and m.confirm_ms is not null join demo_orders o on o.ob_id=a.ob_id and o.ts=a.ts where a.ob_id=? and o.state='candidate' order by a.rowid desc limit 1",(key,)).fetchone()
        if not r or r[1] is None:return None
        available=Decimal(str(r[1]))//s.step*s.step
        if available<=0:return None
        db.execute("update demo_attempts set requested=?,filled=? where rowid=?",(float(qty),float(min(qty,available)),r[0]))
        qty=min(qty,available)
    return float(qty*p/5)

def filled(db,key,stamp):
    db.execute("update demo_attempts set fill_ms=? where rowid=(select max(rowid) from demo_attempts where ob_id=?)",(stamp,key))
    db.execute("update demo_orders set state='filled' where ob_id=?",(key,))

def split(symbol,before,fraction):
    if symbol not in specs:return 0.
    step=specs[symbol].step
    units=round(Decimal(str(before))/step)
    cut=int(units*Decimal(str(fraction)))
    return cut/units if units and 0<cut<units else 0.

def sweep(symbol,sign,q,top,ts):
    """Cost vs executable quote. No invented depth when stale or insufficient."""
    book=books.get(symbol)
    if not book or not 0<=ts-int(book['t'])<=5000 or symbol not in specs:
        return top,None
    levels=book['b' if sign==1 else 'a']
    if not levels or float(levels[0][0])!=top:return top,None
    left,cost=q,0.
    for p,v in levels:
        p,v=float(p),float(v)*float(specs[symbol].mult)
        if not (math.isfinite(p) and math.isfinite(v) and p>0 and v>0) or (p-top)*sign>0:
            return top,None
        take=min(left,v)
        cost+=take*p
        left-=take
        if left<=1e-12:
            return cost/q,max(0.,sign*(top*q-cost))
    return top,None

def settle(db,symbol,row,mark):
    t=int(row['settleTime'])
    rate=float(row['settleRate'])
    if row['symbol']!=symbol or not math.isfinite(rate) or not (math.isfinite(mark) and mark>0):
        raise ValueError('settlement')
    for tid,side,initial in db.execute("""SELECT trade_id,direction,initial_quantity FROM v093_trades
       WHERE symbol=? AND opened_at_ms<? AND (closed_at_ms IS NULL OR closed_at_ms>?)""",(symbol,t,t)):
        qty=initial
        for (detail,) in db.execute("""SELECT details_json FROM v093_trade_events
          WHERE trade_id=? AND event_type LIKE 'TP%' AND timestamp_ms<? ORDER BY id""",(tid,t)):
            qty-=float(json.loads(detail)['fill_quantity'])
        cash=(1 if side=='SHORT' else -1)*max(qty,0)*mark*rate
        if db.execute('INSERT OR IGNORE INTO demo_funding VALUES(?,?,?,?,?,?,?)',
                      (tid,str(row['id']),t,qty,mark,rate,cash)).rowcount:
            db.execute('UPDATE v093_trades SET realized_pnl=realized_pnl+? WHERE trade_id=?',(cash,tid))

async def funding(get,symbol,since,end):
    events=await get('/api/v1/futures/historyFundingRate',symbol=symbol,limit=100)
    if not isinstance(events,list) or not events:raise ValueError('no history')
    if len(events)>=100 and min(int(e['settleTime']) for e in events)>since:
        raise ValueError('funding gap')
    for e in events:
        t=int(e['settleTime'])
        if not since<t<=end:continue
        minute=t//60000*60000
        candles=await get('/quote/v1/markPrice/klines',symbol=symbol,interval='1m',
                          limit=1,**{'from':minute,'to':minute+59999})
        mark=next(float(b['open']) for b in candles['data'] if int(b['time'])==minute)
        with get_db() as db:
            db.execute('BEGIN IMMEDIATE')
            settle(db,symbol,e,mark)
    with get_db() as db:
        db.execute('INSERT OR REPLACE INTO demo_checks VALUES(?,?)',(symbol,end))

async def run():
    async with httpx.AsyncClient(base_url='https://api.toobit.com',timeout=30) as client:
        async def get(path,**args):
            start=time.monotonic()
            res=await client.get(path,params=args)
            if path.endswith('/depth'):health['rtt_ms']=round((time.monotonic()-start)*1000)
            res.raise_for_status()
            return res.json()
        while True:
            try:
                if now()-health['spec_ms']>900000:
                    data=await get('/api/v1/exchangeInfo')
                    fresh={}
                    for c in data['contracts']:
                        if not c['symbol'].endswith('-SWAP-USDT'):continue
                        try:fresh[c['symbol']]=Instrument(c)
                        except (KeyError,ValueError,ArithmeticError):continue
                    if not fresh:raise ValueError('no specs')
                    specs.update(fresh)
                    for k in set(specs)-set(fresh):del specs[k]
                    health['spec_ms']=now()
                with get_db() as db:
                    active=[r[0] for r in db.execute("select distinct symbol from v093_trades where status='ACTIVE'")]
                    watching={r[0] for r in db.execute("select distinct a.symbol from demo_attempts a join demo_orders o on o.ob_id=a.ob_id and o.ts=a.ts where o.state='pending' and a.ts>?",(now()-15000,))}
                async def depth(sym):
                    started=now()
                    snapshot=await get('/quote/v1/depth',symbol=sym,limit=20)
                    observe_depth(sym,snapshot,started,now())
                    if sym in watching:
                        tapes[sym]=await get('/quote/v1/trades',symbol=sym,limit=100)
                for sym in sorted(set(active)|watching):
                    await depth(sym)
                    await asyncio.sleep(.08)
                if now()-health['funding_check_ms']>=60000:
                    end=now()-120000
                    with get_db() as db:
                        due=db.execute("""SELECT t.symbol,min(t.opened_at_ms),c.through_ms
                          FROM v093_trades t LEFT JOIN demo_checks c ON c.symbol=t.symbol
                          WHERE t.closed_at_ms IS NULL OR t.closed_at_ms>coalesce(c.through_ms,0)
                          GROUP BY t.symbol""").fetchall()
                    failed=0
                    for sym,opened,last in due:
                        try:await funding(get,sym,max(opened,(last or 0)-3600000),end)
                        except httpx.HTTPStatusError:raise
                        except Exception:failed+=1
                    health.update(funding_check_ms=now(),incomplete=bool(failed))
                await asyncio.sleep(.55 if watching else 2)
            except Exception as exc:
                health['incomplete']=True
                await asyncio.sleep(120 if getattr(getattr(exc,'response',None),'status_code',0) in (418,429) else 10)

def stats():
    with get_db() as db:
        funding_total=db.execute('SELECT coalesce(sum(cash),0) FROM demo_funding').fetchone()[0]
        maker_entry,taker_entry,exit_cost=db.execute("""SELECT
          coalesce(sum(CASE WHEN r.route='taker' THEN 0 ELSE entry_price*initial_quantity*? END),0),
          coalesce(sum(CASE WHEN r.route='taker' THEN entry_price*initial_quantity*? ELSE 0 END),0),
          coalesce(sum(exit_fees),0) FROM v093_trades LEFT JOIN demo_routes r USING(ob_id)
          WHERE r.ts IS NULL OR r.ts=(SELECT max(ts) FROM demo_routes WHERE ob_id=r.ob_id)""",(MAKER,TAKER)).fetchone()
        fees=maker_entry+taker_entry+exit_cost
        slips=[json.loads(r[0]).get('demo_slip') for r in db.execute(
          "SELECT details_json FROM v093_trade_events WHERE event_type IN ('STOP_LOSS','HARD_LOSS_25_PERCENT_MARGIN')")]
        pending_count=db.execute("SELECT count(*) FROM demo_orders WHERE state='pending' AND ts>?",(now()-15000,)).fetchone()[0]
        paid,received=db.execute("select coalesce(sum(max(0,-cash)),0),coalesce(sum(max(0,cash)),0) from demo_funding").fetchone()
        attempts,fills,delay,partials,lag,spread=db.execute("""select count(*),count(fill_ms),avg(fill_ms-ts),
          coalesce(sum(fill_ms is not null and filled<requested),0),avg(lag),avg(spread) from demo_attempts""").fetchone()
        net=db.execute("select coalesce(sum(realized_pnl),0) from v093_trades").fetchone()[0]
        entry=maker_entry
        tp=0.
        for px,detail in db.execute("select price,details_json from v093_trade_events where event_type glob 'TP[0-9]*'"):
            data=json.loads(detail)
            tp+=data.get("maker_fee",0 if data.get("liquidity")=="taker" else float(px)*data["fill_quantity"]*MAKER)
        resting=db.execute("select count(*) from demo_exit_orders").fetchone()[0]
        peak=1000.
        dd=0.
        for (eq,) in db.execute('select equity_usd from v093_equity_snapshots order by timestamp_ms'):
            peak=max(peak,eq)
            dd=max(dd,100*(1-eq/peak))
        recent=[dict(r) for r in db.execute('''SELECT a.symbol,a.ts,m.limit_price,
            e.eligible_ms-a.ts AS delay,m.queued_ms-a.ts AS queued,e.source,
            coalesce(r.route || ' · ','') || coalesce(e.reason,'historical: reason unavailable') AS reason
            FROM demo_attempts a LEFT JOIN demo_match m ON m.attempt=a.rowid
            LEFT JOIN demo_evidence e ON e.ob_id=a.ob_id AND e.ts=a.ts
            LEFT JOIN demo_routes r ON r.ob_id=a.ob_id AND r.ts=a.ts ORDER BY a.rowid DESC LIMIT 20''')]
        return dict(health,**feed.status,depth_timing=depth_status(),verified_passive=sum(x[4]=="verified-passive" for x in exit_queue.values() if len(x)>4),exit_intents=resting,exit_queued=len(exit_queue),recent=recent,gross=net+fees-funding_total,net=net,maker=entry+tp,taker=max(0,fees-entry-tp),
                    paid=paid,received=received,fill_rate=100*fills/attempts if attempts else None,
                    missed=max(0,attempts-fills-pending_count),attempts=attempts,partials=partials,mean_fill_ms=delay,
                    feed_lag_ms=lag,mean_spread=spread,drawdown=dd,fees=fees,funding=funding_total,slippage=sum(x for x in slips if x is not None),
                    missing=slips.count(None),pending=pending_count,stale=now()-health['spec_ms']>1800000 or now()-health['funding_check_ms']>150000)

_bar_cache=(None,{})
def cached_bars(symbol,interval,start,end,path='/run/mcore-public984/bars.json'):
    global _bar_cache
    duration={'15m':900000,'1h':3600000,'4h':14400000,'1d':86400000}.get(interval)
    if not duration or end-start>4*duration:return None
    try:
        import os
        mtime=os.stat(path).st_mtime_ns
        if _bar_cache[0]!=(path,mtime):
            with open(path) as f:_bar_cache=((path,mtime),json.load(f))
        data=_bar_cache[1].get(interval,{}).get(symbol,[])
        rows=[r for r in data if start<=r[0] and r[0]+duration<=end]
        if rows and all(row[0]==start+i*duration for i,row in enumerate(rows)):return rows
        # Allow the primary market feed to finish its bulk cycle before REST fallback.
        if end-(start+duration)<90000 and 0<=now()-mtime//1000000<90000:return []
    except (OSError,ValueError,TypeError,KeyError):
        pass
    return None


# Persist one reduce-only intent per unfilled target. The strategy owns the
# dynamic cut and the remaining lot size, resolved at execution.
def init_exits(db):
    db.execute("""CREATE TABLE IF NOT EXISTS demo_exit_orders(
        trade_id TEXT, idx INTEGER, symbol TEXT, direction TEXT, target REAL,
        posted INTEGER, PRIMARY KEY(trade_id,idx))""")
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v093_trades'").fetchone():
        return
    stamp="CAST((julianday('now')-2440587.5)*86400000 AS INTEGER)"
    sql=f"""INSERT INTO demo_exit_orders
        SELECT NEW.trade_id,j.key,NEW.symbol,NEW.direction,j.value,{stamp}
        FROM json_each(NEW.targets_json) j
        WHERE NEW.status='ACTIVE' AND j.key>=NEW.target_index
        ON CONFLICT(trade_id,idx) DO UPDATE SET target=excluded.target,posted=excluded.posted
        WHERE target<>excluded.target;"""
    db.executescript(f"""
      CREATE TRIGGER IF NOT EXISTS exit_post984 AFTER INSERT ON v093_trades BEGIN {sql} END;
      CREATE TRIGGER IF NOT EXISTS exit_sync984 AFTER UPDATE OF targets_json,target_index,status ON v093_trades
      WHEN NEW.status<>OLD.status OR NEW.targets_json<>OLD.targets_json OR NEW.target_index<>OLD.target_index
      BEGIN
        DELETE FROM demo_exit_orders WHERE trade_id=NEW.trade_id AND
          (NEW.status<>'ACTIVE' OR idx<NEW.target_index OR idx>=json_array_length(NEW.targets_json));
        {sql}
      END;
      DELETE FROM demo_exit_orders;
      INSERT INTO demo_exit_orders SELECT t.trade_id,j.key,t.symbol,t.direction,j.value,{stamp}
        FROM v093_trades t,json_each(t.targets_json) j WHERE t.status='ACTIVE' AND j.key>=t.target_index;
    """)


exit_queue={}

def observe_depth(symbol,book,started,received):
    # Store receipt metadata separately from exchange event time. No clock
    # used by entry matching, stop sweeps or live prices is renewed here.
    previous=books.get(symbol)
    book['_received']=received
    book['_started']=started
    if (previous and previous.get('_received',0)<=started and
        previous.get('t')==book.get('t') and previous.get('a')==book.get('a')
        and previous.get('b')==book.get('b') and
        0<=previous.get('_received',0)-previous.get('_started',-5000)<=1500):
        book['_prior']=previous['_received']
    books[symbol]=book


def quiet_exit(symbol,eligible,cutoff):
    # Two independent HTTP observations plus the latest live stream book.
    # This can establish passivity only. Unknown FIFO requires a later
    # strict trade-through even when the target is inside visible depth.
    book=books.get(symbol)
    frames=feed.depths.get(symbol,())
    if not book or not frames or '_prior' not in book:return None
    ws=frames[-1]
    if not (eligible<=book['_prior']<=book['_started']<=book['_received']<=cutoff
            and 500<=book['_received']-book['_prior']<=15000
            and cutoff-book['_received']<=5000 and book['_received']-book['_started']<=1500
            and 0<=cutoff-feed.status.get('sample_ms',-20000)<=15000
            and 0<int(book['t'])==ws['t']<=book['_started']
            and cutoff-ws['t']<=120000 and book['b'] and book['a']
            and ws['b'][0]==book['b'][0] and ws['a'][0]==book['a'][0]):return None
    return book,'verified-passive'


def depth_status():
    t=now()
    return {sym:dict(event_age_ms=t-int(book['t']),receipt_age_ms=t-book['_received'],
                     request_ms=book['_received']-book['_started'],
                     ws_age_ms=t-feed.depths[sym][-1]['t'] if feed.depths.get(sym) else None)
            for sym,book in list(books.items()) if '_received' in book and 't' in book and t-book['_received']<60000}


def stage_exits(db,cutoff):
    global exit_queue
    orders={}
    active=[]
    rows=db.execute('SELECT * FROM demo_exit_orders ORDER BY idx').fetchall()
    for key,i,sym,side,target,posted in rows:
        active.append(sym)
        old=exit_queue.get((key,i))
        if old and old[:2]==(target,posted):
            orders[key,i]=old
            continue
        spec=specs.get(sym)
        frame=eligible_depth(sym,posted+350,cutoff) or quiet_exit(sym,posted+350,cutoff)
        if not spec or not frame:continue
        depth=frame[0]
        long=side=='LONG'
        bid,ask=float(depth['b'][0][0]),float(depth['a'][0][0])
        if not 0<bid<ask or (bid>=target if long else ask<=target):continue
        levels=depth['a' if long else 'b']
        visible=float(levels[-1][0])>=target if long else float(levels[-1][0])<=target
        ahead=sum((Decimal(str(q))*spec.mult for p,q in levels if Decimal(str(p))==Decimal(str(target))),Decimal(0)) if visible else None
        quiet=frame[1]=='verified-passive'
        orders[key,i]=(target,posted,depth['_received'] if quiet else int(depth['t']),None if quiet else ahead,frame[1])
    maker_proof.advance(rows,orders,specs,cutoff,db)
    exit_queue=orders
    return active


def close_exit(trade,sign,stamp,price,fraction,idx=None):
    # Protective triggers become eligible only now. No earlier passive
    # execution is possible at the stop without exiting prematurely.
    qty=trade.remaining_quantity*fraction
    if idx is None:
        price,slip=sweep(trade.symbol,sign,qty,price,stamp)
        pnl=trade._close_fraction(fraction,price,TAKER)
        return pnl,price,dict(liquidity='taker',maker_qty=0.,taker_qty=qty,maker_fee=0.,
            taker_fee=price*qty*TAKER,demo_slip=slip,queue_source=None,queued_ms=None)
    order=exit_queue.get((trade.trade_id,idx))
    spec=specs.get(trade.symbol)
    maker,audit=maker_proof.estimate(trade,idx,order,sign,price,stamp,qty,spec)
    trade.exit_watermark=trade.current_tp_stamp=stamp
    taker=qty-maker
    rate=(maker*MAKER+taker*TAKER)/qty
    pnl=trade._close_fraction(fraction,price,rate)
    return pnl,price,dict(**audit,liquidity='mixed' if maker and taker else 'maker' if maker else 'taker',
        maker_qty=maker,taker_qty=taker,maker_fee=price*maker*MAKER,taker_fee=price*taker*TAKER,
        demo_slip=None,queue_source=order[4] if order and len(order)>4 else None,queued_ms=order[2] if order else None)
