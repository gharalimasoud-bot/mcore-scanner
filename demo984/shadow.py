"""Forward execution study. Paper and Demo are opened read-only."""
import asyncio, json, sqlite3, time
from pathlib import Path
from decimal import Decimal as D
import httpx
from app import maker_feed as feed
from app.trading.demo_sizing import Instrument

ROOT=Path('/var/lib/mcore-shadow984')
PAPER='/opt/mcore-v0980-native/data/mcore-v0980-native.db'
DEMO='/opt/mcore-sim984/data/simulation.db'
MODELS={'A':15000,'B':15000,'C':30000,'D':15000,'E':0}
MAKER,TAKER=.0002,.0008
clock=lambda:int(time.time()*1000)
wanted=set()

def read(path):
    db=sqlite3.connect('file:'+path+'?mode=ro',uri=True,timeout=.2)
    db.row_factory=sqlite3.Row
    db.execute('pragma query_only=ON')
    return db

def price(mode,bid,ask,tick,sign):
    b,a=D(str(bid)),D(str(ask))
    if mode=='E':return a if sign==1 else b
    if mode=='A':return b if sign==1 else a
    return max(b,a-tick) if sign==1 else min(a,b+tick)

def order(mode,bid,ask,spec,sign,t,lag=350):
    p=price(mode,bid,ask,spec.tick,sign)
    return dict(limit=str(p),at=t,eligible=t+max(350,lag),state='pending',replaced=0)

def fill(o,t,q):
    o.update(state='filled',fill=t,qty=float(q),px=float(o['limit']))

def advance(o,mode,spec,sign,start,now,frames,tape,qty,expiry):
    if o['state']!='pending':return
    end=min(start+MODELS[mode],expiry-1,(start//900000+1)*900000-1)
    for book in frames:
        t=book['t']
        if t<=o.get('cursor',0) or t<o['eligible'] or t>min(now,end) or now-t>5000:continue
        b,a=D(str(book['b'][0][0])),D(str(book['a'][0][0]))
        if not 0<b<a:continue
        o['cursor']=t
        p=D(o['limit'])
        if 'queued' not in o:
            if (a<=p if sign==1 else b>=p):
                o.update(state='post-only')
                return
            levels=book['b' if sign==1 else 'a']
            if sign*(p-D(str(levels[-1][0])))<0:continue
            o.update(queued=t,ahead=str(sum(D(str(v))*spec.mult for x,v in levels if D(str(x))==p)))
            continue
        # The strict trade-through clears the displayed FIFO. Touching cannot fill.
        if (a<p if sign==1 else b>p):
            volume=sum((D(str(x['q']))*spec.mult for x in tape if
                o['queued']<x['t']<=t and t-x['t']<=5000 and x['ibm'] is (sign==1)
                and sign*(D(str(x['p']))-p)<0),D(0))
            if volume>=spec.step:
                fill(o,t,min(qty,volume//spec.step*spec.step))
                return
        if mode=='D' and t-o['at']>=1500 and o['replaced']<4:
            new=price(mode,b,a,spec.tick,sign)
            if sign*(new-p)>0 and sign*(new-D(o['cap']))<=0:
                o.update(order(mode,b,a,spec,sign,t),cap=o['cap'],replaced=o['replaced']+1)
                if 'equity' in o:
                    qty,err=spec.size(D(o['equity']),new)
                    if err:
                        o.update(state='unknown')
                        return
                o.pop('queued',None)
                o.pop('ahead',None)
    if now>end:o['state']='missed' if 'queued' in o else 'unknown'

def score(o,sign,events,closed):
    if o['state']!='filled':return
    left=o['qty']
    fees=left*o['px']*(TAKER if o['mode']=='E' else MAKER)
    gross=0.
    gaps=[]
    for tm,kind,px,detail in events:
        if tm<o['fill'] or not px:continue
        tp=kind.startswith('TP')
        if not tp and kind not in ('STOP_LOSS','HARD_LOSS_25_PERCENT_MARGIN','TRADE_CLOSED'):continue
        if not left:break
        cut=left*json.loads(detail)['fraction_remaining_closed'] if tp else left
        gross+=sign*(px-o['px'])*cut
        fees+=px*cut*TAKER
        left-=cut
        gaps.append(tm)
    o.update(fees=fees,net=gross-fees,closed=bool(closed and left<1e-10),exits=len(gaps))

def summary(data):
    out=[]
    for mode in MODELS:
        rows=[(v,v['models'][mode]) for v in data]
        f=[(v,o) for v,o in rows if o['state']=='filled']
        closed=[o for v,o in f if o.get('closed')]
        def mean(xs):return sum(xs)/len(xs) if xs else None
        out.append(dict(model=mode,fills=len(f),miss=sum(o['state'] in ('missed','post-only') for v,o in rows),
            unknown=sum(o['state']=='unknown' for v,o in rows),pending=sum(o['state']=='pending' for v,o in rows),
            delay=mean([o['fill']-v['start'] for v,o in f]),
            bps=mean([v['sign']*(o['px']/v['entry']-1)*10000 for v,o in f]),
            fees=sum(o['fees'] for v,o in f),net=sum(o['net'] for o in closed),
            closed=len(closed),wins=sum(o['net']>0 for o in closed)))
    return out

class Study:
    def __init__(self):
        self.p=read(PAPER)
        self.d=read(DEMO)
        self.db=sqlite3.connect(ROOT/'study.db')
        self.db.executescript('CREATE TABLE IF NOT EXISTS epoch(t INTEGER); CREATE TABLE IF NOT EXISTS samples(id TEXT PRIMARY KEY,doc TEXT);')
        with self.db:self.db.execute('insert into epoch select ? where not exists(select 1 from epoch)',(clock(),))
        self.start=self.db.execute('select t from epoch').fetchone()[0]
        self.data={k:json.loads(v) for k,v in self.db.execute('select * from samples')}
        self.last=0

    def step(self,specs):
        global wanted
        now=clock()
        pending=set()
        rows=self.p.execute('SELECT trade_id,ob_id,symbol,direction,entry_price,opened_at_ms,closed_at_ms,initial_quantity,target_index FROM v093_trades WHERE opened_at_ms>=?',(self.start,)).fetchall()
        for k,key,sym,direction,e,t,close,initial,index in rows:
            v=self.data.get(k)
            spec=specs.get(sym)
            sign=1 if direction=='LONG' else -1
            if v is None:
                v=dict(start=t,sign=sign,entry=e,models={},symbol=sym)
                r=self.d.execute('SELECT bid,ask,eligible_ms,lag FROM demo_routes JOIN demo_evidence USING(ob_id,ts) JOIN demo_attempts USING(ob_id,ts) WHERE ob_id=? AND ts=?',(key,t)).fetchone()
                frames=[x for x in feed.depths.get(sym,()) if 0<=t-x['t']<=2000]
                b,a=(r[0],r[1]) if r else ((float(frames[-1]['b'][0][0]),float(frames[-1]['a'][0][0])) if frames else (0,0))
                exp=self.p.execute('SELECT expires_at_ms FROM ob_setups WHERE ob_id=?',(key,)).fetchone()
                v['expiry']=exp[0] if exp else t+30000
                for m in MODELS:
                    o=dict(state='unknown')
                    if spec and (m=='E' or (0<b<a and (a if sign==1 else b)==e and now-t<5000)):
                        o=order(m,b or e,a or e,spec,sign,t,r[2]-t if r else 350)
                        o['cap']=str(e)
                        o['equity']=str(initial*e*4)
                        q,err=spec.size(D(o['equity']),D(o['limit']))
                        if err:o['state']='unknown'
                        elif m=='E':fill(o,t,q)
                    o['mode']=m
                    v['models'][m]=o
                self.data[k]=v
            if v.get('finished'):continue
            before=json.dumps(v) if 'saved' in v else ''
            events=self.p.execute('SELECT timestamp_ms,event_type,price,details_json FROM v093_trade_events WHERE trade_id=? ORDER BY timestamp_ms,id',(k,)).fetchall()
            first_exit=min([tm for tm,kind,_,_ in events if kind.startswith('TP')]+[close or t+31000])
            for m,o in v['models'].items():
                if o['state']=='pending':
                    if spec:
                        q,_=spec.size(D(str(initial*e*4)),D(o['limit']))
                        advance(o,m,spec,sign,t,now,feed.depths.get(sym,()),feed.prints.get(sym,()),q,min(first_exit,v['expiry']))
                    elif now-t>30000:o['state']='unknown'
                    if o['state']=='pending':pending.add(sym)
                score(o,sign,events,close)
            v.update(saved=True,finished=bool(close and all(o['state']!='pending' for o in v['models'].values())))
            doc=json.dumps(v)
            if before!=doc:
                with self.db:self.db.execute('INSERT OR REPLACE INTO samples VALUES(?,?)',(k,doc))
        if now-self.last<2000:
            wanted=wanted|pending
            return
        ready=[r[0] for r in self.p.execute("""SELECT symbol FROM ob_setups WHERE status='WAITING_1M_RETEST'
            AND retest_confirmed_at_ms IS NOT NULL AND expires_at_ms>? ORDER BY retest_confirmed_at_ms DESC LIMIT 12""",(now,))]
        wanted=set(list(dict.fromkeys(list(pending)+ready))[:12])
        demo={r[0]:r[1:] for r in self.d.execute('select ob_id,opened_at_ms,entry_price,closed_at_ms,target_index from v093_trades where opened_at_ms>=?',(self.start,))}
        pairs=[(r,demo[r[1]]) for r in rows if r[1] in demo]
        ref=[r for r in rows if r[6]]
        def avg(xs):return sum(xs)/len(xs) if xs else None
        matched_exits=[(r,x) for r,x in pairs if r[6] and x[2]]
        report=dict(specs=len(specs),entryGapBp=avg([abs(x[1]/r[4]-1)*10000 for r,x in pairs]),
            exitGapMs=avg([abs(r[6]-x[2]) for r,x in matched_exits]),
            updated=now,start=self.start,total=len(rows),models=summary(list(self.data.values())),streams=feed.status['stream_symbols'],
            matched=len(pairs),extra=len(demo)-len(pairs),paperClosed=len(ref),
            closedMatch=sum(bool(r[6] and x[2] and abs(r[6]-x[2])<=1000 and r[8]==x[3]) for r,x in pairs),
            entryMatch=sum(abs(r[5]-x[0])<=1000 for r,x in pairs))
        tmp=ROOT/'summary.tmp'
        tmp.write_text(json.dumps(report))
        tmp.replace(ROOT/'summary.json')
        self.last=now

async def main():
    feed.watch=lambda:set(wanted)
    study=Study()
    task=asyncio.create_task(feed.stream())
    specs={}
    async def contracts():
        async with httpx.AsyncClient(timeout=6) as client:
            while True:
                try:
                    res=await client.get('https://api.toobit.com/api/v1/exchangeInfo')
                    fresh={}
                    for c in res.json()['contracts']:
                        try:fresh[c['symbol']]=Instrument(c)
                        except (KeyError,ValueError,ArithmeticError):continue
                    if not fresh:raise ValueError()
                    specs.clear()
                    specs.update(fresh)
                    await asyncio.sleep(900)
                except Exception:
                    await asyncio.sleep(60)
    loader=asyncio.create_task(contracts())
    while True:
        if specs:
            try:study.step(specs)
            except sqlite3.OperationalError as exc:print(type(exc).__name__,str(exc)[:100],flush=True)
        await asyncio.sleep(.35 if wanted else 1)

if __name__=='__main__':asyncio.run(main())
