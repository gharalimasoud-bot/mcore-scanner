"""Read-only market references for the sealed observer."""
from pathlib import Path
import json
import os
import re
import sqlite3
from account import ms
from router import cid

RUN=Path('/run/mcore-live983')
VENUE=Path('/run/mcore-venue983')
PRIVATE=Path('/run/mcore-private983/health.json')


def publish(name,obj):
    tmp=RUN/(name+'.next')
    tmp.write_text(json.dumps(obj,allow_nan=False))
    tmp.chmod(0o644)
    os.replace(tmp,RUN/name)


def recent(path,now,ttl=15000):
    try:
        row=json.loads(path.read_text())
        if row.get('execution') is False and 0<=now-row['stamp']<=ttl:return row
    except (OSError,ValueError,TypeError,KeyError,AttributeError):pass
    return {}


def links():
    now=ms()
    private=recent(PRIVATE,now)
    venue=recent(VENUE/'health.json',now)
    return dict(account_link=private.get('linked') is True and private.get('phase')=='online',
                venue_link=0<=now-venue.get('last',0)<15000 and 0<=now-venue.get('spec_ms',0)<1800000,
                live_books=venue.get('frames',0),live_markets=venue.get('markets',0),
                live_symbols=venue.get('watching',0),crossings=venue.get('observed_crossings',0))


SHARED=Path('/run/mcore-input984/signals.json')


def shared_signals(now):
    packet=json.loads(SHARED.read_text())
    if not 0<=now-packet['stamp']<15000:raise ValueError('STALE_SHARED_INPUT')
    return [r for r in packet['rows'] if r['status']=='WAITING_1M_RETEST' and
            r['retest_confirmed_at_ms'] is not None and r['native_confirmation_cursor_ms'] is not None
            and r['expires_at_ms']>now and ('grace_until' not in r or now<r['grace_until'])]


def publish_watch(db,matched):
    now=ms()
    fields=('symbol','direction','ob_low','ob_high','entry','expires_at_ms',
            'native_confirmation_cursor_ms','retest_confirmed_at_ms','native_entry_reason_at_ms')
    setups=[]
    try:
        if matched:
            setups=[dict({k:r[k] for k in fields},tag=cid(str(r['ob_id']))) for r in shared_signals(now)]
    except (OSError,ValueError,TypeError,KeyError):
        matched=False
    publish('watch.json',dict(stamp=now,parity=matched,setups=setups))


def bind_market(source):
    """Keep the bundled ledger helpers on the same read-only candle source."""
    import sqlite3
    from app.core import database

    class Market:
        Row=sqlite3.Row

        @staticmethod
        def connect(path,**kwargs):
            if path!=database.DB_PATH:raise RuntimeError('unexpected path')
            con=sqlite3.connect(source.as_uri()+'?mode=ro',uri=True,timeout=.25)
            con.execute('PRAGMA query_only=ON')
            return con
    database.sqlite3=Market


def candidate(db,row,setup,tick,now):
    from admission import hourly_validity,preview
    from router import native
    book=tuple(row['book'])
    prior=tuple(row['previous'])
    if (row['symbol']!=setup['symbol'] or row['direction']!=setup['direction'] or
        row['tag']!=cid(str(setup['ob_id'])) or setup['status']!=native.PENDING or
        hourly_validity(db,setup,book[2])):raise ValueError('inactive')
    # Demo can update its rejection cursor for this same crossing before
    # the observer opens SQLite. Use the pre-crossing cursor vetted by the
    # market stream. Never infer it from a later candle or reset a live setup.
    if 'cursor_at_watch' in row:
        if row['cursor_at_watch']!=setup['native_confirmation_cursor_ms']:
            raise ValueError('CONFIRMATION_CHANGED')
        setup=dict(setup,native_entry_reason_at_ms=row['reason_at_watch'])
    top=native.entry_quote(setup,prior,book,now)
    if top is None:raise ValueError('crossing expired')
    if db.execute('SELECT 1 FROM native_retired_ob WHERE ob_id=?',(setup['ob_id'],)).fetchone():
        raise ValueError('retired')
    # Normalized flat-account projection for market-side filters only.
    # This never represents account equity. Private sizing is a separate step.
    plan=preview(db,setup,top,book,now,.25,tick,[],100.)
    if float(row['px'])!=top:
        plan=preview(db,setup,float(row['px']),book,now,.25,tick,[],100.)
    return dict(tag=row['tag'],book=book,signal=dict(symbol=setup['symbol'],direction=setup['direction'],
        ob_low=setup['ob_low'],ob_high=setup['ob_high'],entry=setup['entry'],expires_at_ms=setup['expires_at_ms'],admitted=True,ts=book[2],
        bid=book[0],ask=book[1],native_confirmation_cursor_ms=setup['native_confirmation_cursor_ms']),
        slots=plan['slots'],stop=plan['stop'],targets=plan['targets'],barriers=plan['context']['dynamic']['barriers'])


class Projections:
    def __init__(self):
        self.cursor=0
        self.handled=set()
        self.accepted=0
        self.rejected=0
        self.last_reason=None
        self.cache={}

    def poll(self,db,matched):
        source=VENUE/'crossings.json'
        if not matched or not source.exists():return
        stat=source.stat()
        if stat.st_mtime_ns==self.cursor:return
        data=json.loads(source.read_text())
        self.cursor=stat.st_mtime_ns
        if not 0<=ms()-data['stamp']<=5000:return
        if ms()-self.cache.get('stamp',0)>=900000:
            self.cache=json.loads((VENUE/'specs.json').read_text())
        if not 0<=ms()-self.cache['stamp']<1800000:return
        if len(self.handled)>1024:self.handled=set()
        from router import Instrument
        plans=[]
        for row in data['rows']:
            ident=(row['tag'],row['book'][2])
            if ident in self.handled or not 0<=ms()-ident[1]<=5000:continue
            self.handled.add(ident)
            try:
                contract=self.cache['contracts'][row['symbol']]
                tick=str(Instrument(contract).tick)
                setup=next(x for x in shared_signals(ms()) if cid(str(x['ob_id']))==row['tag'])
                plan=candidate(db,row,setup,tick,ms())
                plans.append(dict(plan,contract=contract,spec_stamp=self.cache['stamp']))
                self.accepted+=1
            except (ArithmeticError,KeyError,ValueError,TypeError,StopIteration,RuntimeError,sqlite3.Error) as exc:
                self.rejected+=1
                reason=str(exc)
                self.last_reason=reason if re.fullmatch(r"[A-Z0-9_]{2,64}",reason) else "INCOMPLETE_OR_STALE"
        if plans:publish('plans.json',dict(stamp=ms(),plans=plans))
