"""Public-data observer. No key access, no private client, no exchange writes."""
import csv,http.client,json,os,sqlite3,time,logging
from decimal import Decimal as D
from pathlib import Path
from urllib.parse import urlencode
from parity import is_crypto_usdt_contract
from sizing import CAPS,Instrument,budget,report,positive

BASE=Path(__file__).resolve().parent
CFG=json.loads((BASE/'config.json').read_text())
PAPER='file:/opt/mcore-v0980-native/data/mcore-v0980-native.db?mode=ro'
KILL=Path('/etc/mcore-live983/KILL')
def now():return time.time_ns()//1000000
def js(x):return json.dumps(x,default=str,allow_nan=False)
def fetch(path,**params):
    if path not in ('/api/v1/time','/api/v1/exchangeInfo','/quote/v1/contract/ticker/price',
                    '/quote/v1/depth','/quote/v1/trades'):raise PermissionError()
    c=http.client.HTTPSConnection('api.toobit.com',timeout=6)
    try:
        c.request('GET',path+('?'+urlencode(params) if params else ''))
        r=c.getresponse()
        if r.status in (418,429):
            reset=int(r.getheader('X-Api-Limit-Reset-Timestamp') or 0)
            raise Backoff(max(120,(reset-now())/1000))
        if r.status!=200:raise RuntimeError('public HTTP '+str(r.status))
        return json.loads(r.read())
    finally:c.close()
class Backoff(Exception): pass

def universe():
    start=now()
    server=int(fetch('/api/v1/time')['serverTime'])
    end=now()
    if abs(server-(start+end)//2)>1500 or end-start>2500:raise ValueError('clock')
    info=fetch('/api/v1/exchangeInfo')
    prices={x['s']:D(x['p']) for x in fetch('/quote/v1/contract/ticker/price')}
    markets={x['symbol']:x for x in info['contracts'] if is_crypto_usdt_contract(x)}
    if 'BTC-SWAP-USDT' not in markets:raise ValueError('universe')
    rows=[report(c,prices.get(k,D(0))) for k,c in sorted(markets.items())]
    with open('eligibility.tmp','w') as f:
        writer=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        writer.writeheader();writer.writerows(rows)
    os.replace('eligibility.tmp','eligibility.csv')
    Path('specs.tmp').write_text(js(markets))
    os.replace('specs.tmp','specs.json')
    counts={n:[sum(r.get(k+str(n))=='OK' for r in rows) for k in ('entry','three50','three75')] for n in CAPS}
    print('Public size checks',len(markets),counts,flush=True)
    return markets,counts

def queue(book,sign,price,mult):
    bid,ask=positive(book['b'][0][0]),positive(book['a'][0][0])
    if bid>=ask:raise ValueError('crossed')
    if sign*(price-(ask if sign==1 else bid))>=0:return None
    levels=book['b' if sign==1 else 'a']
    if sign*(price-D(levels[-1][0]))<0:raise ValueError('outside depth')
    # Upper bound on queue when public volume units are ambiguous.
    return sum((positive(q)*max(mult,D(1)) for p,q in levels if sign*(D(p)-price)>=0),D(0))

def consume(row,tape,s):
    # Only strictly subsequent aggressive prints through our price count.
    sign=row['sign'];ahead=D(row['queue']);volume=D(0)
    for x in tape:
        if int(x['t'])<=row['cursor'] or x['ibm'] is not (sign==1):continue
        if sign*(positive(x['p'])-D(row['price']))<0:
            volume+=positive(x['q'])*min(D(1),s.mult)
    row['cursor']=max([row['cursor']]+[int(x['t']) for x in tape])
    row['queue']=max(D(0),ahead-volume)
    fill=min(D(row['qty'])-D(row['filled']),max(D(0),volume-ahead)//s.step*s.step)
    row['filled']=D(row['filled'])+fill
    return fill

def baseline(levels,qty,mult):
    left=qty;cost=D(0)
    for p,q in levels:
        take=min(left,positive(q)*min(mult,D(1)))
        left-=take;cost+=take*positive(p)
        if left==0:return cost/qty
    return None

def assess(t,policy,s,book,equity,stamp):
    sign=1 if t['direction']=='LONG' else -1
    price=D(str(t['entry_price']));stop=D(str(t['initial_stop']))
    qty,error=s.size(equity,price)
    barriers=[D(str(v)) for v in policy['barriers']]
    targets=json.loads(t['targets_json'],parse_float=D)
    exits=s.exits(qty,targets,sign,barriers,stop) if qty else 'NO_QTY'
    taker=baseline(book['a' if sign==1 else 'b'],qty,s.mult) if qty else None
    ahead=queue(book,sign,price,s.mult)
    row=dict(symbol=t['symbol'],opened=t['opened_at_ms'],price=price,sign=sign,
        bid=book['b'][0][0],ask=book['a'][0][0],intended=budget(equity)[1]/price,
        qty=qty,contracts=qty/s.mult,margin=qty*price/5,fees=None,stop=stop,
        stop_grid=s.validate(qty,stop),native_coverage='UNVERIFIED',partials=exits or 'OK',
        taker_vwap=taker,taker_slippage=sign*(taker-price) if taker else None,
        maker_slippage=None,post_cross=ahead is None,queue=ahead,filled=0,
        cursor=max(stamp,int(book['t'])),latency=stamp-t['opened_at_ms'])
    reason=error or row['stop_grid'] or exits
    if not s.market:reason=reason or 'MARKET_FILTER_UNKNOWN'
    if sign*(D(row['bid' if sign==1 else 'ask'])-stop)<=0:reason='STOP_BREACHED'
    if ahead is None:reason=reason or 'POST_ONLY_CROSS'
    row['status']=reason or 'RESTING'
    return row

def save(db,k,r):
    with db:db.execute('insert or replace into shadow values(?,?)',(k,js(r)))

def publish(db,counts,health):
    rows=[json.loads(x[0]) for x in db.execute('select payload from shadow order by rowid desc')]
    times=[x['fill_ms'] for x in rows if 'fill_ms' in x]
    fills=[r for r in rows if D(str(r.get('filled',0)))>0]
    paired=[r for r in fills if r.get('taker_vwap')]
    result=dict(stamp=now(),feed=health,kill=KILL.exists(),capital=CFG['capital'],
        eligible=counts.get(30,[None]*3),signals=len(rows),cross=sum(bool(r.get('post_cross')) for r in rows),
        unfilled=sum(r.get('cancelled',False) and not D(str(r['filled'])) for r in rows),
        cancelled=sum(bool(r.get('cancelled')) for r in rows),fills=len(fills),
        resting=sum(r['status']=='RESTING' for r in rows),
        baseline=sum(bool(r.get('taker_vwap')) for r in rows),
        paired=len(paired),gross_delta=sum((D(str(r['filled']))*r['sign']*(D(r['taker_vwap'])-D(r['price'])) for r in paired),D(0)) if paired else None,
        fill_ms=round(sum(times)/len(times)) if times else None,
        recent=[[r['symbol'],r['status']] for r in sorted(rows,key=lambda x:x['opened'],reverse=True)[:10]])
    tmp=Path('public/status.tmp');tmp.write_text(js(result));tmp.chmod(0o644);tmp.replace('public/status.json')

def run():
    if CFG['execution'] is not False or (CFG['capital'],CFG['leverage'],CFG['margin'],CFG['mode'],CFG['max_positions'])!=('30',5,'0.05','ISOLATED',1):raise SystemExit(2)
    start=now()
    paper=sqlite3.connect(PAPER,uri=True,timeout=1)
    paper.row_factory=sqlite3.Row
    paper.execute('pragma query_only=ON')
    db=sqlite3.connect('shadow.db')
    db.execute('create table if not exists shadow(id text primary key,payload text)')
    for k,data in db.execute('select * from shadow').fetchall():
        r=json.loads(data)
        if r['status']=='RESTING':
            r.update(status='RESTART_CANCEL',cancelled=True);save(db,k,r)
    markets={};counts={};refresh=resume=0;pending={};busy=None
    while True:
        health='OK'
        try:
            if now()<resume:raise RuntimeError('backoff')
            if now()>=refresh:
                markets,counts=universe();refresh=now()+900000
            trades=paper.execute("""select t.*,p.policy from v093_trades t left join dynamic_plans p using(trade_id)
              where opened_at_ms>? order by opened_at_ms""",(start,)).fetchall()
            for t in trades:
                k=t['trade_id'];sym=t['symbol'];age=now()-t['opened_at_ms']
                if k==busy and t['status']!='ACTIVE':busy=None
                if k in pending:
                    r=pending[k]
                    if t['status']!='ACTIVE' or t['target_index'] or age>=CFG['max_rest_ms']:
                        r.update(status='EXPIRED_OR_INVALID',cancelled=True)
                    else:
                        tape=fetch('/quote/v1/trades',symbol=sym,limit=100)
                        if now()-t['opened_at_ms']>=CFG['max_rest_ms']:
                            r.update(status='LATENCY_CANCEL',cancelled=True)
                        elif consume(r,tape,Instrument(markets[sym])):
                            # Shadow only. Freeze on any fill, never simulate an uncovered remainder.
                            r.update(status='FILL_COVERAGE_UNVERIFIED',maker_slippage=0,
                                     fill_ms=now()-t['opened_at_ms'],cancelled=r['filled']<r['qty'])
                            busy=k
                    save(db,k,r)
                    if r['status']!='RESTING':pending.pop(k)
                    continue
                if age<CFG['latency_ms'] or db.execute('select 1 from shadow where id=?',(k,)).fetchone():continue
                r=dict(symbol=sym,opened=t['opened_at_ms'],price=t['entry_price'],status='STALE_OR_INVALID')
                if t['status']=='ACTIVE' and not t['target_index'] and age<=5000:
                    try:
                        b=fetch('/quote/v1/depth',symbol=sym,limit=20)
                        stamp=now()
                        if not 0<=stamp-int(b['t'])<=5000 or stamp-t['opened_at_ms']>5000:raise ValueError('stale')
                        r=assess(t,json.loads(t['policy']),Instrument(markets[sym]),b,D(CFG['capital']),stamp)
                        if busy or pending:r['status']='CAPACITY'
                        if r['status']=='RESTING':pending[k]=r
                    except (KeyError,ValueError,TypeError,ArithmeticError,IndexError):
                        r['status']='UNVERIFIED_BOOK_OR_PLAN'
                save(db,k,r)
        except Exception as e:
            health=type(e).__name__
            logging.warning('Shadow suspended %s',health)
            resume=now()+int(1000*(e.args[0] if isinstance(e,Backoff) else 15))
            for k,r in pending.items():
                r.update(status='FEED_CANCEL',cancelled=True);save(db,k,r)
            pending.clear()
        publish(db,counts,health)
        time.sleep(1)

if __name__=='__main__':run()
