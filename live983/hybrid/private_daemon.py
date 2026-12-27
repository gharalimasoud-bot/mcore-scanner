"""Memory-only private session. Never export secrets, balances or order identifiers."""
import asyncio
import json
import logging
import os
from pathlib import Path
import socket
import struct
import time
from locked_plan import follow

from account import KILL,LEV,market,ms,number
from private_link import Private,Stream,check_lock,notice

BASE=Path('/run/mcore-private983')
SOCKET=BASE/'control.sock'
STATUS=BASE/'health.json'
STEPS=('empty','authentication','account','fees','margin','history','stream','online','retry','closed')


class Monitor:
    def __init__(self):
        self.task=None
        self.phase='empty'
        self.info={}
        self.last=0

    def public(self):
        return dict(stamp=ms(),phase=self.phase,execution=False,linked=self.phase=='online' and
                    0<=ms()-self.last<45000 and KILL.is_file())

    def report(self):
        return dict(self.public(),step=self.info.get('step','empty'),**{
            k:v for k,v in self.info.items() if k!='step'})

    def at(self,stage):
        if stage not in STEPS:raise ValueError('unknown stage')
        self.phase=stage
        self.info['step']=stage

    async def once(self,reader,symbol):
        self.info={}
        self.at('authentication')
        access=await asyncio.to_thread(reader.permissions)
        self.info.update(access)
        self.at('account')
        await asyncio.to_thread(reader.snapshot)
        self.at('fees')
        fees=await asyncio.to_thread(reader.rates,symbol)
        self.info['rates']={k:str(v) for k,v in fees.items()}
        self.at('margin')
        rows=await asyncio.to_thread(reader.get,LEV,symbol=symbol)
        found=[x for x in rows if x.get('symbolId')==symbol]
        self.info['isolated5']=len(found)==1 and found[0].get('marginType')=='ISOLATED' and number(found[0]['leverage'])==5
        self.at('history')
        fills=await asyncio.to_thread(reader.fills,symbol,ms()-3600000)
        if any(f['symbol']!=symbol for f in fills):raise ValueError('foreign symbol')
        self.at('stream')
        token=await asyncio.to_thread(reader.start_stream)
        async with Stream('wss://stream.toobit.com/api/v1/ws/'+token,proxy=None,open_timeout=8,
                          close_timeout=2,max_size=2097152,ping_interval=15,ping_timeout=8) as ws:
            pong=await ws.ping()
            await asyncio.wait_for(pong,6)
            # Subscribe first, then reconcile in full. Every notification
            # invalidates the snapshot, including out-of-order and duplicate events.
            next_read=0
            renew=time.monotonic()+1800
            while True:
                check_lock()
                if time.monotonic()>=renew:
                    await asyncio.to_thread(reader.keepalive,token)
                    renew=time.monotonic()+1800
                if time.monotonic()>=next_read:
                    self.phase='account'
                    balance,positions,orders,stops=await asyncio.to_thread(reader.snapshot)
                    self.info.update(funded=balance.equity>0,flat=not (positions or orders or stops or balance.used))
                    self.last=ms()
                    self.at('online')
                    next_read=time.monotonic()+30
                try:raw=await asyncio.wait_for(ws.recv(),timeout=2)
                except asyncio.TimeoutError:continue
                signal=notice(raw)
                if isinstance(signal,dict):await ws.send(json.dumps(signal))
                elif signal:
                    self.phase='account'
                    self.last=0
                    next_read=0
                    await asyncio.sleep(.8)

    async def loop(self,reader,symbol):
        plans=asyncio.create_task(follow(self,reader))
        try:await self.connection(reader,symbol)
        finally:
            plans.cancel()
            await asyncio.gather(plans,return_exceptions=True)

    async def connection(self,reader,symbol):
        delay=5
        while KILL.is_file():
            try:await self.once(reader,symbol)
            except asyncio.CancelledError:raise
            except Exception:
                self.last=0
                self.phase='retry'
                # Never repeat a failed authentication indefinitely.
                if self.info.get('step')=='authentication':return
                await asyncio.sleep(delay)
                delay=min(180,delay*2)

    async def dispatch(self,request):
        action=request.get('action')
        if action=='status':return self.report()
        if action=='drop':
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task,return_exceptions=True)
            self.task=None
            self.info={}
            self.phase='empty'
            self.last=0
            return self.report()
        if action!='attach':raise PermissionError()
        check_lock()
        if self.task and not self.task.done():return dict(error='already attached')
        sym=market(request['symbol'])
        reader=Private(request['key'],request['secret'])
        self.task=asyncio.create_task(self.loop(reader,sym))
        return dict(accepted=True)

    async def client(self,inp,out):
        try:
            pid,uid,gid=struct.unpack('3i',out.get_extra_info('socket').getsockopt(
                socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if uid!=0:raise PermissionError()
            request=json.loads(await asyncio.wait_for(inp.readline(),3))
            result=await self.dispatch(request)
            out.write(json.dumps(result,allow_nan=False).encode()+b'\n')
            await out.drain()
        except Exception:pass
        finally:out.close()

    async def run(self):
        check_lock()
        SOCKET.unlink(missing_ok=True)
        async with await asyncio.start_unix_server(self.client,path=str(SOCKET),limit=4096):
            SOCKET.chmod(0o600)
            while True:
                check_lock()
                temp=STATUS.with_suffix('.next')
                temp.write_text(json.dumps(self.public()))
                temp.chmod(0o644)
                os.replace(temp,STATUS)
                await asyncio.sleep(3)


if __name__=='__main__':
    logging.disable(logging.CRITICAL)
    try:asyncio.run(Monitor().run())
    except BaseException:raise SystemExit(1) from None
