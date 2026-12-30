"""Public, bounded evidence for Demo. No orders or Paper connections."""
import asyncio
import json
import time
from app.core.database import get_db
from app.exchange.toobit_ws import ToobitMarketWebSocket

depths = {}
prints = {}
# Longer evidence ring for the off-loop TP worker only. Entry and quote
# handlers keep their original small immutable buffers.
from collections import deque
exit_tape = {}
status = dict(stream_symbols=0, stream_frames=0, stream_reconnects=0)
clock = lambda: time.time_ns() // 1000000


def watch():
    with get_db() as db:
        cutoff = clock()
        pending = [r[0] for r in db.execute("""SELECT s.symbol FROM demo_orders o
            JOIN ob_setups s ON s.ob_id=o.ob_id WHERE o.state='pending' AND o.ts>?""",
            (cutoff-15000,))]
        if pending:
            from app.demo import prime_depth
            db.execute("PRAGMA busy_timeout=0")
            prime_depth(db,cutoff)
        from app.demo import stage_exits
        active = stage_exits(db,cutoff)
        from app import maker_proof, demo
        import sqlite3
        try:
            active.extend(maker_proof.review(db,cutoff,demo.MAKER,demo.TAKER))
        except sqlite3.OperationalError as exc:
            if 'locked' not in str(exc):raise
            db.rollback()
        ready = [r[0] for r in db.execute("""SELECT symbol FROM ob_setups
            WHERE status='WAITING_1M_RETEST' AND retest_confirmed_at_ms IS NOT NULL
            AND native_confirmation_cursor_ms IS NOT NULL AND expires_at_ms>?
            ORDER BY retest_confirmed_at_ms DESC LIMIT 24""", (cutoff,))]
        expired = db.execute("SELECT 1 FROM demo_orders WHERE state='pending' AND ts<? LIMIT 1",
                             (cutoff-17000,)).fetchone()
        if expired:
            db.execute("PRAGMA busy_timeout=100")
            db.execute("UPDATE demo_orders SET state='expired' WHERE state='pending' AND ts<?",
                       (cutoff-17000,))
    return set(list(dict.fromkeys(pending+active+ready))[:12])


def ingest(msg):
    symbol = msg['symbol']
    for x in msg.get('data', []):
        t = int(x['t'])
        if msg['topic'] == 'depth':
            if not x.get('a') or not x.get('b') or float(x['b'][0][0]) >= float(x['a'][0][0]):
                continue
            frames = depths.get(symbol, ())
            if frames and frames[-1]['t'] >= t:
                continue
            depths[symbol] = frames[-63:] + (dict(t=t,b=x['b'][:20],a=x['a'][:20]),)
        elif msg['topic'] == 'trade' and isinstance(x.get('m'), bool):
            if not x.get('v') or not (float(x['p'])>0 and float(x['q'])>0):
                continue
            rows = prints.get(symbol, ())
            if any(r['v']==x['v'] for r in rows):
                continue
            item=dict(t=t,received=clock(),p=x['p'],q=x['q'],v=x['v'],ibm=x['m'])
            prints[symbol] = rows[-255:] + (item,)
            if symbol not in exit_tape:exit_tape[symbol]=deque(maxlen=4096)
            exit_tape[symbol].append(item)
    status['stream_frames'] += 1


async def stream():
    while True:
        try:
            wanted = await asyncio.to_thread(watch)
            if not wanted:
                await asyncio.sleep(1)
                continue
            async with ToobitMarketWebSocket._connect(max_queue=16) as ws:
                subscribed = set()
                refresh = heartbeat = sent = 0
                last = clock()
                while wanted:
                    if clock() >= refresh:
                        wanted = await asyncio.to_thread(watch)
                        for event, symbols in [('cancel', subscribed-wanted), ('sub', wanted-subscribed)]:
                            for symbol in symbols:
                                for topic in ('depth','trade'):
                                    await ws.send(json.dumps(dict(symbol=symbol,topic=topic,event=event,
                                                                 params=dict(binary=False))))
                                if event=='cancel':
                                    depths.pop(symbol,None)
                                    prints.pop(symbol,None)
                                    exit_tape.pop(symbol,None)
                        subscribed = wanted
                        status['stream_symbols'] = len(wanted)
                        refresh = clock()+1000
                    if clock()-last > 20000:
                        raise TimeoutError()
                    if clock() >= heartbeat:
                        sent = clock()
                        await ws.send(json.dumps({'ping':sent}))
                        heartbeat = sent+8000
                    try:
                        msg = json.loads(await asyncio.wait_for(ws.recv(),1))
                    except asyncio.TimeoutError:
                        continue
                    last = clock()
                    if 'pong' in msg:
                        status['stream_rtt_ms'] = last-sent
                        status['sample_ms'] = last
                    elif msg.get('symbol') in subscribed and msg.get('topic') in ('depth','trade') and msg.get('data'):
                        ingest(msg)
        except Exception as exc:
            status['stream_reconnects'] += 1
            status['last_stream_error'] = type(exc).__name__
            await asyncio.sleep(3)
        finally:
            status['stream_symbols'] = 0
            depths.clear()
            from app import maker_proof
            maker_proof.history={}
            maker_proof.prior_tp={}
            from app import demo
            demo.exit_queue={}
            prints.clear()
            exit_tape.clear()
