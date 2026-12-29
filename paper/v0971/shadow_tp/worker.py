"""Forward paired TP1 experiment. Run in its own interpreter only."""
import asyncio, json, os, sqlite3, sys, time, traceback
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
import httpx, websockets
from app.core import database

@contextmanager
def source():
    db=sqlite3.connect(database.DB_PATH.resolve().as_uri()+'?mode=ro',uri=True,timeout=.25)
    db.row_factory=sqlite3.Row
    try:
        yield db
    finally:
        db.close()

database.get_db=source
from app.trading import hybrid_migration as migration, native_execution as ex, dynamic, smart_targets as st
from app.strategy.ob_hybrid import Trade
from app.exchange.toobit import price_tick
# Bypass just the final cap, keeping even the admission barrier check.
st.margin_tp1=lambda entry,sign,first,tick:first
demo=None
def now():
    return time.time_ns()//1000000

def summary(pairs):
    def stats(rows):
        eligible=[r for r in rows if not r['protected']]
        return dict(net=round(sum(r['net'] for r in rows),6),hits=sum(r['hits']>0 for r in rows),
                    wr=round(100*sum(r['hits']>0 for r in eligible)/len(eligible),2) if eligible else None)
    return [stats([p[i] for p in pairs]) for i in (0,1)]

def result(net,hits,reason):
    return dict(net=net,hits=hits,protected=not hits and reason in (ex.HALF_R_REASON,ex.LOCK_REASON))

def activation(db,r):
    for row in db.execute("select details_json from v093_setup_events where ob_id=? and event_type='TRADE_ACTIVATED' order by id desc",(r['ob_id'],)):
        a=json.loads(row[0])
        if a['trade_id']==r['trade_id']:
            return a
    raise ValueError('missing activation')

def create(db,r,a,original,tick):
    t=r['opened_at_ms']
    policy=dict(filled=0,bucket=t//ex.M15)
    def select(*args,**kw):
        return st.choose_adaptive_targets(*args,**kw,dynamic=policy,price_tick=tick)
    plan=migration.plan(r,a,t,selector=select)
    assert abs(plan['targets'][0]-original)<1e-10*original
    z=Trade(r['trade_id'],r['symbol'],r['direction'],r['entry_price'],r['margin_usd'],r['leverage'])
    z.initial_quantity=z.remaining_quantity=r['initial_quantity']
    z.initial_stop=z.stop=r['initial_stop']
    z.stop_updates=json.loads(r['stop_updates_json'])[:1]
    z.entry_rate=demo.entry_rate(db,r['ob_id']) if demo else ex.FEE_RATE
    z.realized_pnl=-z.entry_rate*z.entry*z.initial_quantity
    z.targets=plan['targets']
    z.methods=[x['method'] for x in plan['target_details']]
    z.ob_edge=r['edge']
    z.price_tick=tick
    z.dynamic=policy
    z.last=t
    z.received=now()
    z.posted={str(i):t for i in range(len(z.targets))}
    z.received=now()
    return z

def stage(z):
    if demo:
        store.execute('delete from demo_exit_orders where trade_id=?',(z.trade_id,))
        if z.status=='ACTIVE':
            store.executemany('insert into demo_exit_orders values(?,?,?,?,?,?)',
                [(z.trade_id,i,z.symbol,z.direction,p,z.posted[str(i)]) for i,p in enumerate(z.targets) if i>=z.target_index])

def advance(db,r,a,z,bid,ask,t):
    book=(bid,ask,t,now())
    if t<=z.last or not ex.quote_valid(book,now()):
        return False
    z.last=t
    z.received=now()
    old=z.target_index
    events=ex.execute_quote(z,book,now(),confirmed_stop=ex.confirmed_stop_close(db,z,r['opened_at_ms'],t))
    if z.status!='ACTIVE':
        z.reason=events[-1].get('reason')
        stage(z)
        return True
    if old!=z.target_index or t//ex.M15>z.dynamic['bucket']:
        mark=bid if z.direction=='LONG' else ask
        row=dict(r,target_index=z.target_index,targets_json=json.dumps(z.targets),status='ACTIVE')
        data,policy=dynamic.prepare(row,a,z.methods,z.dynamic,t,mark,price_tick=z.price_tick)
        policy.update(effective=t,new_from=len(z.targets))
        z.targets=data['targets']
        z.methods=[x['method'] for x in data['target_details']]
        z.dynamic=policy
        if z.target_index>=3:
            dynamic.tighten(z,t,policy['swings'])
        for i in range(len(z.targets)):
            z.posted.setdefault(str(i),t)
        stage(z)
        return True
    return bool(events)

def write(key,d):
    store.execute('insert or replace into pairs values(?,?)',(key,json.dumps(d,default=str)))
    store.commit()

def poll(db):
    global active
    rows=db.execute("""select t.*,s.entry edge from v093_trades t left join ob_setups s on t.ob_id=s.ob_id
        where opened_at_ms>=?""",(epoch,)).fetchall()
    pairs=[]
    changed=missing=0
    for r in rows:
        k=r['trade_id']
        rec=store.execute('select data from pairs where id=?',(k,)).fetchone()
        d=json.loads(rec[0]) if rec else {}
        try:
            if not rec:
                a=activation(db,r)
                original=a['target_details'][0].get('original_tp1')
                d=dict(changed=bool(original))
                if original:
                    if now()-r['opened_at_ms']>10000:
                        raise ValueError('late discovery')
                    sym=r['symbol']
                    if demo:
                        demo.specs[sym]=demo.Instrument(contracts[sym])
                    tick=demo.specs[sym].tick if demo else price_tick(contracts[sym])
                    z=create(db,r,a,original,tick)
                    stage(z)
                    active[k]=(r,a,z)
                    d['trade']=vars(z)
                write(k,d)
            if d.get('changed') and not d.get('excluded') and k not in active and d['trade']['status']=='ACTIVE':
                # A restart crossed an unobserved quote interval.
                d['excluded']=True
                write(k,d)
            if k in active and now()-active[k][2].received>60000:
                raise ValueError('symbol quote gap')
            if r['status']!='ACTIVE' and not d.get('excluded'):
                cash=db.execute('select coalesce(sum(cash),0) from demo_funding where trade_id=?',(k,)).fetchone()[0] if demo else 0
                actual=result(r['realized_pnl']-cash,r['target_index'],json.loads(r['stop_updates_json'])[-1]['reason'])
                if not d['changed'] or (not actual['hits'] and not d['trade']['target_index']):
                    if k in active:
                        active.pop(k)
                        d['trade']['status']='SHARED_EXIT'
                        write(k,d)
                    pairs.append((actual,actual))
                elif d['trade']['status']!='ACTIVE':
                    z=d['trade']
                    pairs.append((actual,result(z['realized_pnl'],z['target_index'],z['reason'])))
        except Exception:
            traceback.print_exc()
            d['excluded']=True
            write(k,d)
            active.pop(k,None)
        changed+=bool(d.get('changed'))
        missing+=bool(d.get('excluded'))
    out=dict(since=epoch,updated=now(),feed=last_feed,total=len(rows),changed=changed,excluded=missing,
             settled=len(pairs),stats=summary(pairs))
    tmp=root/'new.json'
    tmp.write_text(json.dumps(out,allow_nan=False))
    tmp.chmod(0o644)
    tmp.replace(root/'status.json')

async def loop(db):
    global last_feed
    async with websockets.connect('wss://stream.toobit.com/quote/ws/v1',ping_interval=None) as ws:
        sent=set()
        ping=check=0
        start=now()
        while True:
            if now()-check>=2000:
                check=now()
                poll(db)
                wanted={('BTC-SWAP-USDT','bookTicker')}
                for r,a,z in active.values():
                    wanted.add((z.symbol,'bookTicker'))
                    if demo:
                        wanted.update((z.symbol,x) for x in ('depth','trade'))
                for sym,topic in wanted^sent:
                    await ws.send(json.dumps(dict(symbol=sym,topic=topic,event='sub' if (sym,topic) in wanted else 'cancel',params=dict(binary='false'))))
                sent=wanted
            if now()-ping>9000:
                ping=now()
                await ws.send(json.dumps({'ping':ping}))
            if now()-max(start,last_feed)>30000:
                raise TimeoutError('no fresh quotes')
            try:
                msg=json.loads(await asyncio.wait_for(ws.recv(),.5))
            except asyncio.TimeoutError:
                continue
            topic=msg.get('topic')
            if not msg.get('data'): continue
            if isinstance(msg['data'],dict): msg['data']=[msg['data']]
            if demo and topic in ('depth','trade'):
                demo.feed.ingest(msg)
                sym=msg['symbol']
                if topic=='depth' and demo.feed.depths.get(sym):
                    demo.books[sym]=demo.feed.depths[sym][-1]
                    demo.stage_exits(store,now())
                continue
            if topic!='bookTicker': continue
            for x in msg['data']:
                t=int(x['E'])
                if abs(t-now())>5000 or float(x['b'])>=float(x['a']): continue
                last_feed=now()
                for k,(r,a,z) in list(active.items()):
                    if z.symbol!=(x.get('s') or msg.get('symbol')): continue
                    try:
                        if advance(db,r,a,z,float(x['b']),float(x['a']),t):
                            write(k,dict(changed=True,trade=vars(z)))
                            if z.status!='ACTIVE': active.pop(k)
                    except Exception:
                        traceback.print_exc()
                        write(k,dict(changed=True,excluded=True))
                        active.pop(k)

if __name__=='__main__':
    mode=sys.argv[1]
    if mode=='demo':
        from app import demo
    root=Path(os.environ['STATE_DIRECTORY'])
    store=sqlite3.connect(root/'shadow.db')
    store.executescript('create table if not exists pairs(id text primary key,data text); create table if not exists start(ts integer); create temp table demo_exit_orders(trade_id,idx,symbol,direction,target,posted);')
    contracts={x['symbol']:x for x in httpx.get('https://api.toobit.com/api/v1/exchangeInfo',timeout=15).json()['contracts']}
    active={}
    last_feed=0
    with source() as db:
        store.execute('insert into start select ? where not exists(select 1 from start)',(now(),))
        store.commit()
        epoch=store.execute('select ts from start').fetchone()[0]
        asyncio.run(loop(db))
