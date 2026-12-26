"""Public data only. SQLite tables belong exclusively to the demo process."""
import asyncio, json, math, time
from decimal import Decimal
from app.trading.demo_sizing import Instrument
from app.core.database import get_db
import httpx

# Published VIP 0 futures schedule, not the user's account rate.
MAKER=0.0002
TAKER=0.0008
specs={}
books={}
health={'funding_check_ms':0,'spec_ms':0,'incomplete':True}
now=lambda:time.time_ns()//1000000

def init():
    with get_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS demo_funding(
          trade_id TEXT, settlement TEXT, ts INTEGER, qty REAL, mark REAL,
          rate REAL, cash REAL, PRIMARY KEY(trade_id,settlement));
        CREATE TABLE IF NOT EXISTS demo_orders(
          ob_id TEXT PRIMARY KEY, ts INTEGER, price REAL, state TEXT);
        CREATE TABLE IF NOT EXISTS demo_checks(symbol TEXT PRIMARY KEY, through_ms INTEGER);
        UPDATE demo_orders SET state='restart_cancel' WHERE state='pending';
        """)

def pending(db,setup,quote,book):
    """Simulate post-only at inside passive touch. Require a later trade-through proxy."""
    key=setup['ob_id']
    bid,ask,t,_=book
    long=setup['direction']=='LONG'
    r=db.execute("select ts,price from demo_orders where ob_id=? and state='pending'",(key,)).fetchone()
    if r is None:
        if quote is not None and 0<bid<ask:
            db.execute("insert or replace into demo_orders values(?,?,?,'pending')",
                       (key,t,bid if long else ask))
        return None
    start,limit=r
    if t-start>15000 or t>=setup['expires_at_ms'] or t//900000!=start//900000:
        db.execute("update demo_orders set state='expired' where ob_id=?",(key,))
    elif t-start>=350 and (ask<limit if long else bid>limit):
        db.execute("update demo_orders set state='candidate' where ob_id=?",(key,))
        return limit
    return None

def size(symbol,price,equity):
    if symbol not in specs or not 0<=now()-health['spec_ms']<1800000:
        return None
    p=Decimal(str(price))
    qty,error=specs[symbol].size(Decimal(str(equity)),p)
    return None if error else float(qty*p/5)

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
            res=await client.get(path,params=args)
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
                async def depth(sym):
                    books[sym]=await get('/quote/v1/depth',symbol=sym,limit=20)
                await asyncio.gather(*(depth(s) for s in active))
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
                await asyncio.sleep(2)
            except Exception as exc:
                health['incomplete']=True
                await asyncio.sleep(120 if getattr(getattr(exc,'response',None),'status_code',0) in (418,429) else 10)

def stats():
    with get_db() as db:
        funding_total=db.execute('SELECT coalesce(sum(cash),0) FROM demo_funding').fetchone()[0]
        fees=db.execute('SELECT coalesce(sum(entry_price*initial_quantity*?+exit_fees),0) FROM v093_trades',(MAKER,)).fetchone()[0]
        slips=[json.loads(r[0]).get('demo_slip') for r in db.execute(
          "SELECT details_json FROM v093_trade_events WHERE event_type IN ('STOP_LOSS','HARD_LOSS_25_PERCENT_MARGIN')")]
        pending_count=db.execute("SELECT count(*) FROM demo_orders WHERE state='pending' AND ts>?",(now()-15000,)).fetchone()[0]
        return dict(health,fees=fees,funding=funding_total,slippage=sum(x for x in slips if x is not None),
                    missing=slips.count(None),pending=pending_count,stale=now()-health['spec_ms']>1800000 or now()-health['funding_check_ms']>150000)
