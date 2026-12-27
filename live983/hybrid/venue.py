"""Public venue connection for the locked Live build. No API credentials."""
import asyncio
import http.client
import json
import os
from pathlib import Path
import websockets
from account import KILL,market,ms
from app.exchange.toobit import is_crypto_usdt_contract
from router import native,Instrument,route

WATCH=Path('/run/mcore-live983/watch.json')
BASE=Path('/run/mcore-venue983')
PROBE='BTC-SWAP-USDT'
WS='wss://stream.toobit.com/quote/ws/v1'


def get(path):
    if path not in ('/api/v1/time','/api/v1/exchangeInfo'):raise ValueError('public path')
    c=http.client.HTTPSConnection('api.toobit.com',timeout=6)
    try:
        c.request('GET',path)
        resp=c.getresponse()
        if resp.status!=200:raise ValueError('unavailable')
        return json.loads(resp.read(16777216))
    finally:c.close()


def metadata():
    start=ms()
    delta=int(get('/api/v1/time')['serverTime'])-(ms()+start)//2
    if abs(delta)>1000 or ms()-start>2000:raise ValueError('clock')
    info=get('/api/v1/exchangeInfo')
    specs={}
    for c in info['contracts']:
        if not is_crypto_usdt_contract(c):continue
        try:
            sym=market(c['symbol'])
            spec=Instrument(c)
        except (ValueError,KeyError,ArithmeticError):continue
        if spec.leverage>=5:specs[sym]=c
    if PROBE not in specs:raise ValueError('missing probe')
    return dict(stamp=ms(),offset=delta,contracts=specs)


def publish(name,payload):
    out=BASE/name
    tmp=out.with_suffix('.next')
    tmp.write_text(json.dumps(payload,allow_nan=False,separators=(',',':')))
    tmp.chmod(0o644)
    os.replace(tmp,out)


def watch(specs):
    try:
        data=json.loads(WATCH.read_text())
        if not 0<=ms()-data['stamp']<=15000 or data['parity'] is not True:return {},False
        rows={}
        for row in data['setups']:
            sym=market(row['symbol'])
            if sym in specs and row['expires_at_ms']>ms():rows.setdefault(sym,[]).append(row)
        return rows,True
    except (OSError,ValueError,KeyError,TypeError):
        return {},False


def quotes(msg,subscribed,now):
    if msg.get('topic')!='bookTicker':return
    rows=msg.get('data',[])
    if isinstance(rows,dict):rows=[rows]
    for item in rows:
        try:
            sym=item.get('s') or msg.get('symbol')
            if sym not in subscribed or msg.get('symbol',sym)!=sym:continue
            book=(float(item['b']),float(item['a']),int(item['E']),now)
            if native.quote_valid(book,now) and book[0]<book[1]:yield sym,book
        except (ValueError,KeyError,TypeError,OverflowError):continue


class Venue:
    def __init__(self):
        self.specs={}
        self.sample=0
        self.offset=0
        self.n=0
        self.crossings=0
        self.restarts=0
        self.last=0

    async def stream(self):
        prev={}
        wanted=set()
        setups={}
        self.last=0
        ping=0
        review=0
        attempts=[]
        async with websockets.connect(WS,proxy=None,open_timeout=9,close_timeout=2,
                                      ping_interval=None,max_size=2097152) as ws:
            started=ms()
            while KILL.is_file():
                now=ms()
                if not 0<=now-self.sample<900000:return
                if now-max(started,self.last)>25000:raise TimeoutError()
                if now>=review:
                    setups,ok=watch(self.specs)
                    new=set(setups)|{PROBE}
                    for event,symbols in [('cancel',wanted-new),('sub',new-wanted)]:
                        for sym in sorted(symbols):
                            prev.pop(sym,None)
                            await ws.send(json.dumps(dict(symbol=sym,topic='bookTicker',
                                event=event,params=dict(binary='false'))))
                    wanted=new
                    publish('health.json',dict(stamp=now,last=self.last,frames=self.n,
                        markets=len(self.specs),watch_ready=ok,watching=len(wanted),
                        offset=self.offset,spec_ms=self.sample,observed_crossings=self.crossings,
                        reconnects=self.restarts,execution=False))
                    review=now+3000
                if now>=ping:
                    await ws.send(json.dumps(dict(ping=now)))
                    ping=now+10000
                try:raw=await asyncio.wait_for(ws.recv(),1)
                except asyncio.TimeoutError:continue
                received=ms()
                for sym,book in quotes(json.loads(raw),wanted,received):
                    old=prev.get(sym)
                    if old and book[2]<=old[2]:continue
                    self.last=received
                    self.n+=1
                    prev[sym]=book
                    if not old:continue
                    for setup in setups.get(sym,()):
                        if native.entry_quote(setup,old,book,received) is None:continue
                        tick=Instrument(self.specs[sym]).tick
                        mode,px=route(setup['direction'],tick,book[0],book[1])
                        self.crossings+=1
                        attempts.append(dict(symbol=sym,direction=setup['direction'],previous=old,
                            book=book,initial=mode,px=str(px),tag=setup['tag'],
                            reason_at_watch=setup.get('native_entry_reason_at_ms'),
                            cursor_at_watch=setup['native_confirmation_cursor_ms']))
                        attempts=[r for r in attempts[-40:] if received-r['book'][2]<=15000]
                        publish('crossings.json',dict(stamp=received,rows=attempts))
        raise PermissionError('missing lock')

    async def run(self):
        delay=3
        while KILL.is_file():
            try:
                if not self.sample or ms()-self.sample>=900000:
                    data=await asyncio.to_thread(metadata)
                    self.specs=data['contracts']
                    self.sample=data['stamp']
                    self.offset=data['offset']
                    publish('specs.json',data)
                await self.stream()
                delay=3
            except Exception:
                self.restarts+=1
                publish('health.json',dict(stamp=ms(),execution=False,last=0))
                await asyncio.sleep(delay)
                delay=min(60,delay*2)


if __name__=='__main__':asyncio.run(Venue().run())
