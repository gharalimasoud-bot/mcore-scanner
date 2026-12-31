"""Demo-only process entry point. Consume shared market decisions, never Paper fills."""
import asyncio
import json
import logging
import httpx
import time
from fastapi import APIRouter
from common_feed import ROOT, WAIT, FIELDS, DUR, now
from app import main
from app.core.database import get_db
from app.exchange.toobit import stable_base, ToobitClient
from app.market.data_engine import DataEngine, ToobitMarketWebSocket
from app.trading.native_execution import trail_active

log=logging.getLogger('shared_demo')
app=main.app
original=main.v093_overview
state=dict(stamp=0,rows=[],versions={},bar=0,unexpected=0)
last_file=None
mutable=('touch_count','last_touch_at_ms','retest_confirmed_at_ms','native_confirmation_cursor_ms',
         'native_mss_at_ms','native_mss_level','direction_score','direction_score_json','score','score_json')
UPSERT='INSERT INTO ob_setups ('+','.join(FIELDS)+') VALUES ('+','.join(':'+k for k in FIELDS)+') ON CONFLICT(ob_id) DO UPDATE SET '+','.join(k+'=excluded.'+k for k in mutable)+' WHERE ob_setups.status="WAITING_1M_RETEST" AND ob_setups.trade_id IS NULL'


def merge(db,rows,t,invalid=()):
    # Never reactivate an OB already consumed by this portfolio.
    protected={r[0] for r in db.execute("""SELECT ob_id FROM v093_trades
        UNION SELECT ob_id FROM native_retired_ob WHERE ob_id IN (SELECT value FROM json_each(?))""",
        (json.dumps([r['ob_id'] for r in rows]),))}
    wanted={r['ob_id'] for r in rows}
    local={r[0] for r in db.execute("SELECT ob_id FROM ob_setups WHERE status=?",(WAIT,))}
    pending={r[0] for r in db.execute("SELECT ob_id FROM demo_orders WHERE state='pending' AND ts>=?",(t-15000,))}
    for key in local-wanted-pending:
        db.execute("""UPDATE ob_setups SET status=?,native_entry_reason='SHARED_SIGNAL_ENDED'
                WHERE ob_id=? AND status=? AND trade_id IS NULL""",("INVALIDATED" if key in invalid else "EXPIRED",key,WAIT))
    db.executemany(UPSERT,[r for r in rows if r['ob_id'] not in protected])
    for item in rows:
        if 'shallow_source' not in item or item['ob_id'] in protected:
            continue
        stamp,raw=item['shallow_source']
        db.execute("""INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json)
            SELECT ?,'ENTRY_REJECTED',?,? WHERE NOT EXISTS(
            SELECT 1 FROM v093_setup_events WHERE ob_id=? AND event_type='ENTRY_REJECTED'
            AND json_extract(details_json,'$.reason')='OB_SHALLOW_15_FAST_3M')""",
            (item['ob_id'],stamp,raw,item['ob_id']))
        db.execute("""UPDATE ob_setups SET native_entry_reason_at_ms=? WHERE ob_id=?
            AND native_entry_reason_at_ms IS NULL AND trade_id IS NULL""",(stamp,item['ob_id']))
    visible={r[0] for r in db.execute('SELECT ob_id FROM ob_setups WHERE status=?',(WAIT,))}
    return len((wanted-protected)-visible)+len(visible-wanted-pending)


def ingest(root=ROOT,force=False):
    global last_file
    path=root/'signals.json'
    ident=path.stat().st_mtime_ns
    if not force and last_file==ident:return False
    packet=json.loads(path.read_text())
    t=now()
    if not 0<=t-packet['stamp']<15000 or set(packet['versions'])!=set(DUR):raise ValueError('stale input')
    rows=[r for r in packet['rows'] if 'grace_until' not in r or t<min(r['grace_until'],r['expires_at_ms'])]
    bar=state['bar']
    latest=dict(state.get('latest',{}))
    changed=False
    for tf,step in DUR.items():
        if not force and state['versions'].get(tf)==packet['versions'][tf]:continue
        part=json.loads((root/(tf+'.json')).read_text())
        if part['version']!=packet['versions'][tf]:raise ValueError('incomplete snapshot')
        bars=part['rows']
        if not bars or any(x[1]!=tf or x[2]+step>t or x[2]%step for x in bars):raise ValueError('invalid bars')
        latest[tf]=max(x[2] for x in bars)
        if tf=='15m':bar=latest[tf]
        with get_db() as db:
            prior={(r[0],r[2]):tuple(r) for r in db.execute("""SELECT symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades FROM candles
              WHERE interval=? AND timestamp>=?""",(tf,min(x[2] for x in bars)))}
        delta=[x for x in bars if prior.get((x[0],x[2]))!=tuple(x)]
        for idx in range(0,len(delta),300):
            with get_db() as db:
                db.executemany("""INSERT OR REPLACE INTO candles(symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades)
                                VALUES(?,?,?,?,?,?,?,?,?,?)""",delta[idx:idx+300])
        changed=True
    with get_db() as db:
        db.execute('BEGIN IMMEDIATE')
        # A local position or retired setup must never reappear as a grace signal.
        if any('grace_until' in r for r in rows):
            used={r[0] for r in db.execute("SELECT ob_id FROM v093_trades UNION SELECT ob_id FROM native_retired_ob")}
            rows=[r for r in rows if 'grace_until' not in r or r['ob_id'] not in used]
        mismatch=merge(db,rows,t,packet.get("invalid",()))
    state.update(stamp=packet['stamp'],versions=packet['versions'],rows=rows,bar=bar,latest=latest,unexpected=mismatch)
    last_file=ident
    if mismatch:log.warning('Local setup differences: %d',mismatch)
    return changed


def healthy():
    t=now()
    return (0<=t-state['stamp']<15000 and all(state.get('latest',{}).get(tf,0)>=t//step*step-step for tf,step in DUR.items())
            and not state['unexpected'])


def shared_list():
    return main.ledger._serialize_setup_rows([dict(r,targets_json=None) for r in state['rows']])


def counts():
    out={k:dict(LONG=0,SHORT=0) for k in ('waiting','approved')}
    for r in state['rows']:
        if not stable_base(r['symbol']):
            out['approved' if r['status']==WAIT and r['retest_confirmed_at_ms'] is not None else 'waiting'][r['direction']]+=1
    return out


class ResilientAPI:
    """Keep the original rate limiter and deadlines across pool replacement."""
    def __init__(self,delegate):
        self.delegate=delegate
        self.delegate.client.timeout.pool=.35
        self.renewed=float('-inf')
        self.retiring=set()

    def __getattr__(self,name):
        return getattr(self.delegate,name)

    async def get(self,path,params=None):
        current=self.delegate.client
        try:
            return await self.delegate.get(path,params)
        except httpx.PoolTimeout:
            if current is self.delegate.client and time.monotonic()-self.renewed>30:
                self.renewed=time.monotonic()
                fresh=ToobitClient().client
                fresh.timeout.pool=.35
                self.delegate.client=fresh
                task=asyncio.create_task(self.drain(current))
                self.retiring.add(task)
                task.add_done_callback(self.retiring.discard)
                log.warning('Replaced exhausted Demo REST pool')
            # Do not retry an old quote. The next check requires fresh evidence.
            raise

    async def drain(self,client):
        try:await asyncio.sleep(22)
        finally:await client.aclose()

    async def close(self):
        for task in self.retiring:task.cancel()
        await asyncio.gather(*self.retiring,return_exceptions=True)
        await self.delegate.close()


class SharedEngine(DataEngine):
    def __init__(self):
        super().__init__()
        self.api=ResilientAPI(self.api)
        self.configured=self.native_admission
        self.native_admission=False
        self.checked=0
        self.refresh_after=0

    async def refresh(self):
        # A separate bounded client prevents chart requests starving market refresh.
        fresh=ToobitClient()
        try:
            import copy
            proxy=copy.copy(self)
            proxy.api=fresh
            await asyncio.wait_for(proxy.fetch_market(now()),25)
            for key in ('contracts','native_symbols','native_quote_symbols','native_price_ticks','last_market_refresh'):
                setattr(self,key,getattr(proxy,key))
        except Exception:
            log.exception('Market refresh failed; retrying with a new connection')
            self.refresh_after=time.monotonic()+15
        finally:
            await fresh.close()

    async def run_cycle(self):
        clock=time.monotonic()
        if clock>=self.refresh_after and (not self.contracts or clock-self.last_market_refresh>=300):
            if self.bulk_task is None or self.bulk_task.done():
                self.bulk_task=asyncio.create_task(self.refresh())
        if self.contracts and (self.ws_task is None or self.ws_task.done()):
            self.ws_client=ToobitMarketWebSocket(lambda:[x['symbol'] for x in self.contracts],self._on_ws_message,self._on_ws_connection)
            self.ws_task=asyncio.create_task(self.ws_client.run_forever())
        if clock-self.checked>=.4:
            self.checked=clock
            try:
                changed=await asyncio.to_thread(ingest)
                if changed:await asyncio.to_thread(trail_active,now())
            except Exception:
                state["stamp"]=0
                self.native_admission=False
                log.exception('Shared input unavailable')
                return
        self.native_admission=bool(self.contracts) and self.configured and healthy() and clock-self.last_market_refresh<900


router=APIRouter()
@router.get('/api/v093/overview')
def overview():
    out=original()
    out['setup_counts']=counts()
    out['waiting_setups']=sum(sum(side.values()) for side in out['setup_counts'].values())
    return out


@router.get('/api/shared-input')
def info():
    return dict(healthy=healthy(),bar=state['bar'],stamp=state['stamp'],difference=state['unexpected'],counts=counts())


_base_results = main._native_closed_results


def demo_results(closed, protected, active=()):
    # Keep both protection buckets separate from performance, including gap losses.
    excluded = set(protected)
    excluded.update(t['trade_id'] for t in closed if main._profit_lock_exit(t))
    return _base_results(closed, excluded, active)


def demo_half_r_exit(trade):
    if trade.get('status') != 'STOPPED OUT' or trade.get('target_index'):
        return False
    updates = trade.get('stop_updates') or []
    events = trade.get('events') or []
    return bool(updates and updates[-1].get('reason') in
                ('native_half_r_fee_adjusted_entry', 'native_half_r_live_ob')
                and any(e.get('event_type') == 'STOP_LOSS' for e in events)
                and not any(e.get('event_type') == 'TP1' for e in events))


main._half_r_exit = demo_half_r_exit
main._native_closed_results = demo_results
main.DataEngine=SharedEngine
main.list_v093_setups=shared_list
app.router.routes[0:0]=router.routes
