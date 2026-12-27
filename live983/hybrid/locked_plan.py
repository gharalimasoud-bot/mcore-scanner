"""Private, account-sized preflight. There is deliberately no authorization input."""
import json
from pathlib import Path
import sqlite3
from account import ms,number
from execution import Exchange
from router import targets,Instrument,native
from wire import encode

PLANS=Path('/run/mcore-live983/plans.json')


def preview(reader,packet):
    if not 0<=ms()-packet['spec_stamp']<1800000:raise ValueError('metadata age')
    signal=packet['signal']
    book=packet['book']
    symbol=signal['symbol']
    spec=Instrument(packet['contract'])
    if not native.quote_valid(book,ms()):raise ValueError('expired')
    key=packet['tag']+'-'+str(signal['ts'])
    # An unsubmitted preview never becomes an outstanding order after restart.
    db=sqlite3.connect(':memory:')
    try:
        venue=Exchange(db,reader)
        if not venue.recover(stream_ok=True):raise ValueError('unreconciled account')
        req=venue.session.draft(signal,book,ms,packet['contract'],packet['slots'],[],key=key)
        qty=number(req[2]['quantity'])
        exits=list(targets(spec,symbol,signal['direction'],qty,packet['targets'],0,packet['barriers']))
        if not exits or len(exits)!=len(packet['targets']):raise ValueError('incomplete ladder')
        if not native.quote_valid(book,ms()):raise ValueError('expired')
        venue.track(key,spec.mult,signal['ts'])
        # Use the same immutable request validator. Do not sign a real order.
        from execution import validate,require_approval
        validate(req)
        try:require_approval()
        except PermissionError:return 'locked'
        raise RuntimeError('unexpected authorization')
    finally:db.close()


async def follow(monitor,reader):
    import asyncio
    cursor=0
    while True:
        await asyncio.sleep(.2)
        if monitor.phase!='online' or not PLANS.exists():continue
        try:
            stamp=PLANS.stat().st_mtime_ns
            if stamp==cursor:continue
            cursor=stamp
            batch=json.loads(PLANS.read_text())
            if not 0<=ms()-batch['stamp']<5000:continue
            for packet in batch['plans']:
                if not monitor.public()['linked'] or not monitor.info.get('flat'):break
                await asyncio.to_thread(preview,reader,packet)
        except Exception:
            # An unavailable preview can never enable or change the account.
            continue
