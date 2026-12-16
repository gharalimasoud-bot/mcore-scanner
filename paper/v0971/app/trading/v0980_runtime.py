"""One lightweight public-data loop, two independent paper accounts.

No private exchange API, no replay of historical entries, no per-tick DB writes.
Only a single asyncio event loop mutates trading state.
"""
import asyncio
from collections import Counter
from copy import deepcopy
from dataclasses import asdict
import logging
from math import isfinite
import time
import uuid

from app.exchange.toobit import ToobitClient, filter_crypto_contracts
from app.exchange.toobit_ws import ToobitMarketWebSocket
from app.market.candles import parse_candle, INTERVAL_MS
from app.strategy.ob_hybrid import Candle
from app.strategy.v0980 import (
    HOUR, M15, TTL, FEE, MARGIN, LEVERAGE, HARD_LOSS, Quote, Position,
    make_setup, advance_setup, entry_price, plan_result, admission, score_gate,
)
from app.signals.v0980_scoring import evaluate_hourly, btc_slots
from app.trading.v0980_store import Store

LOG=logging.getLogger("mcore.v0980")
TFS=("15m","1h","4h","1d")
MODELS=("Main","Lab")
BTC="BTC-SWAP-USDT"
INITIAL=1000.0
HISTORY=240

def now_ms():
    return time.time_ns()//1_000_000

def expected(stamp,tf):
    d=INTERVAL_MS[tf]
    return stamp//d*d-d

def suffix(rows,tf,stamp):
    """Newest contiguous closed suffix, never an incomplete bar."""
    d=INTERVAL_MS[tf]
    by_time={c.timestamp:c for c in rows
             if c.timestamp%d==0 and c.timestamp+d<=stamp
             and all(isfinite(v) for v in (c.open,c.high,c.low,c.close,c.volume,c.quote_volume))
             and 0<c.low<=min(c.open,c.close)<=max(c.open,c.close)<=c.high
             and c.volume>=0 and c.quote_volume>=0}
    out=[]
    cursor=expected(stamp,tf)
    while cursor in by_time and len(out)<HISTORY:
        out.append(by_time[cursor])
        cursor-=d
    return list(reversed(out))

def strategy_rows(rows):
    return [Candle(c.timestamp,c.open,c.high,c.low,c.close,c.volume) for c in rows]

class Runtime:
    def __init__(self,store,markets,risk_margin_fraction,entry_enabled=False):
        if len(set(markets))!=50 or len(markets)!=50 or BTC not in markets:
            raise ValueError("exactly 50 distinct markets including BTC are required")
        if not 0<risk_margin_fraction<=HARD_LOSS:
            raise ValueError("invalid risk fraction")
        self.store=store
        self.markets=tuple(markets)
        self.market_set=set(markets)
        self.risk=risk_margin_fraction
        self.entry_enabled=bool(entry_enabled)
        self.boot=now_ms()
        self.api=None
        self.ws=None
        self.task=None
        self.ws_task=None
        self.connected=False
        self.validated=False
        self.clock_ok=False
        self.running=False
        self.error=None
        self.rows={}
        self.scores={}
        self.retry={}
        self.ready=set()
        self.processed_bar={}
        self.blocked={}
        self.rejections=Counter()
        self.cursors=store.cursors()
        self.setups={s.ob.ob_id:s for s in store.setups() if not s.invalidated and s.expires>self.boot}
        self.active={m:{} for m in MODELS}
        self.closed_pnl={m:0. for m in MODELS}
        self.closed_stats={m:{"wins":0,"losses":0,"gross_profit":0.,"gross_loss":0.,"trades":0} for m in MODELS}
        self.marks={}
        self.quotes={}
        self.prices={}
        self.attempt={}
        self.last_snapshot=-1
        self.last_mark_save=0
        self.last_server_time=0
        for trade_id,model,symbol,pos,closed,mark in store.trades():
            if model not in MODELS:
                raise ValueError("unexpected paper account")
            if pos.status=="ACTIVE":
                if closed is not None or symbol in self.active[model] or symbol not in self.market_set:
                    raise ValueError("inconsistent active paper trade")
                self.active[model][symbol]=(trade_id,pos)
                if mark is not None:
                    self.marks[trade_id]=mark
            else:
                self._count_closed(model,pos.realized)

    def _count_closed(self,model,pnl):
        self.closed_pnl[model]+=pnl
        stats=self.closed_stats[model]
        stats["trades"]+=1
        stats["wins"]+=int(pnl>0)
        stats["losses"]+=int(pnl<0)
        stats["gross_profit"]+=max(0,pnl)
        stats["gross_loss"]+=max(0,-pnl)

    def equity(self,model):
        value=INITIAL+self.closed_pnl[model]
        for trade_id,p in self.active[model].values():
            mark=self.marks.get(trade_id)
            value+=p.net(mark) if mark is not None else p.realized
        return value

    def connection(self,connected):
        self.connected=connected
        self.quotes.clear()  # reconnect cannot generate a fabricated crossing

    async def on_message(self,payload):
        now=now_ms()
        topic=payload.get("topic")
        items=payload.get("data")
        if not isinstance(items,list):
            items=[items] if isinstance(items,dict) else []
        if topic not in ("wholeBookTicker","wholeRealTime"):
            return
        for item in items:
            try:
                symbol=item.get("s")
                if symbol not in self.market_set:
                    continue
                stamp=int(item.get("E") or payload.get("sendTime") or 0)
                if stamp<=0:
                    continue
                if topic=="wholeRealTime":
                    price=float(item["c"])
                    old=self.prices.get(symbol)
                    if isfinite(price) and price>0 and (old is None or stamp>=old[1]):
                        self.prices[symbol]=(price,stamp,now)
                    continue
                quote=Quote(float(item["b"]),float(item["a"]),stamp,now)
            except (TypeError,ValueError,KeyError,AttributeError):
                continue
            if quote.valid(now):
                self.on_quote(symbol,quote,now)

    def on_quote(self,symbol,quote,now):
        if not quote.valid(now):
            return
        previous=self.quotes.get(symbol)
        if previous is not None and quote.event_ms<=previous.event_ms:
            return
        self.quotes[symbol]=quote
        for model in MODELS:
            current=self.active[model].get(symbol)
            if current is None:
                continue
            trade_id,old=current
            p=deepcopy(old)
            mark=quote.bid if p.plan.direction=="LONG" else quote.ask
            events=p.on_quote(quote,now)
            if events:
                closed=quote.event_ms if p.status!="ACTIVE" else None
                with self.store.transaction():
                    self.store.save_trade(trade_id,model,symbol,p,closed,mark)
                    self.store.save_events(trade_id,quote.event_ms,events)
                if closed is None:
                    self.active[model][symbol]=(trade_id,p)
                else:
                    self.active[model].pop(symbol)
                    self._count_closed(model,p.realized)
            else:
                old.last_event=p.last_event
            if p.status=="ACTIVE":
                self.marks[trade_id]=mark
            else:
                self.marks.pop(trade_id,None)

        if not (self.entry_enabled and self.connected and self.validated and self.clock_ok
                and symbol in self.ready and self.error is None):
            return
        scores=self.scores.get(symbol)
        if not scores or scores["source"]!=expected(quote.event_ms,"1h")+HOUR:
            return
        data={t:self.rows.get((symbol,t),[]) for t in TFS}
        if any(len(data[t])<50 or data[t][-1].timestamp!=expected(quote.event_ms,t) for t in TFS):
            return
        btc={t:self.rows.get((BTC,t),[]) for t in ("1h","4h","1d")}
        if any(len(btc[t])<50 or btc[t][-1].timestamp!=expected(quote.event_ms,t) for t in btc):
            return
        slots=btc_slots(btc)
        for setup in sorted(self.setups.values(),key=lambda x:x.ob.created_at):
            if setup.ob.symbol!=symbol or not score_gate(scores.get(setup.ob.direction),setup.ob.score):
                continue
            for model in MODELS:
                price=entry_price(setup,model,previous,quote,now)
                if price is None:
                    continue
                positions={s:p for s,(_,p) in self.active[model].items()}
                if any(s not in self.quotes or not self.quotes[s].valid(now) for s in positions):
                    continue
                if not admission(self.equity(model),positions,symbol):
                    continue
                if sum(p.plan.direction==setup.ob.direction for p in positions.values())>=slots[setup.ob.direction]:
                    continue
                key=(setup.ob.ob_id,model)
                bucket=quote.event_ms//M15
                if self.attempt.get(key)==bucket:
                    continue
                self.attempt[key]=bucket
                plan,reason=plan_result(setup,price,self.equity(model),
                    strategy_rows(data["15m"]),strategy_rows(data["1h"]),
                    strategy_rows(data["4h"]),quote.event_ms,self.risk)
                if plan is None:
                    self.rejections[model+":"+reason]+=1
                    continue
                # Refuse a position already beyond structural stop on executable exit quote.
                exit_mark=quote.bid if plan.direction=="LONG" else quote.ask
                if (plan.direction=="LONG" and exit_mark<=plan.stop) or (plan.direction=="SHORT" and exit_mark>=plan.stop):
                    continue
                p=Position(plan,quote.event_ms)
                if p.net(exit_mark)<=-HARD_LOSS*plan.margin:
                    continue
                new=deepcopy(setup)
                new.consumed.add(model)
                trade_id=uuid.uuid4().hex
                with self.store.transaction():
                    self.store.save_setup(new)
                    self.store.save_trade(trade_id,model,symbol,p,None,exit_mark)
                    self.store.save_events(trade_id,quote.event_ms,[("ENTRY",price)])
                setup.consumed.add(model)
                self.active[model][symbol]=(trade_id,p)
                self.marks[trade_id]=exit_mark
                LOG.info("Paper entry %s %s %s",model,symbol,setup.ob.direction)

    async def refresh(self,symbol,tf,stamp,semaphore):
        key=(symbol,tf)
        old=self.rows.get(key)
        if old is None:
            old=self.store.candles(symbol,tf)
        current=suffix(old,tf,stamp)
        if len(current)>=50:
            self.rows[key]=current
            return
        if self.retry.get(key,0)>time.monotonic():
            return
        try:
            async with semaphore:
                d=INTERVAL_MS[tf]
                last=max((c.timestamp for c in old),default=-1)
                gap=(expected(stamp,tf)-last)//d
                if old and 0<gap<10:
                    raw=await self.api.klines(symbol,interval=tf,limit=gap+2,
                        start_time=last+d,end_time=stamp)
                    new=[parse_candle(r) for r in raw if int(r[0])+d<=stamp]
                    current=suffix(old+new,tf,stamp)
                if len(current)<50:
                    raw=await self.api.klines(symbol,interval=tf,limit=HISTORY+2,end_time=stamp)
                    new=[parse_candle(r) for r in raw if int(r[0])+d<=stamp]
                    current=suffix(new,tf,stamp)
                if len(current)<50:
                    raise ValueError("latest contiguous closed history missing")
            self.store.save_candles(symbol,tf,current)
            self.rows[key]=current
            self.retry.pop(key,None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.retry[key]=time.monotonic()+15
            LOG.warning("Candle data blocked %s %s: %s",symbol,tf,exc)

    def evaluate_symbol(self,symbol,stamp):
        data={t:self.rows.get((symbol,t),[]) for t in TFS}
        if any(len(data[t])<50 or data[t][-1].timestamp!=expected(stamp,t) for t in TFS):
            self.ready.discard(symbol)
            self.blocked[symbol]="Missing recent contiguous candles"
            return
        hclose=data["1h"][-1].timestamp+HOUR
        marker=(hclose,data["15m"][-1].timestamp)
        if symbol in self.ready and self.processed_bar.get(symbol)==marker:
            return
        scores=self.scores.get(symbol)
        if scores is None or scores["source"]!=hclose:
            scores=evaluate_hourly(data)
            self.scores[symbol]=scores
        prior=self.cursors.get(symbol)
        if prior!=hclose:
            # No historical setup creation on startup/restart.
            candidate=None
            if prior is not None and hclose>prior and hclose>self.boot:
                candidate=make_setup(symbol,strategy_rows(data["1h"]),
                    strategy_rows(data["4h"]),strategy_rows(data["15m"]),hclose,scores)
            with self.store.transaction():
                if candidate is not None and not self.store.db.execute(
                    "SELECT 1 FROM setups WHERE id=?",(candidate.ob.ob_id,)).fetchone():
                    self.store.save_setup(candidate)
                else:
                    candidate=None
                self.store.save_cursor(symbol,hclose)
            if candidate is not None:
                self.setups[candidate.ob.ob_id]=candidate
            self.cursors[symbol]=hclose
        m15=strategy_rows(data["15m"])
        for key,s in list(self.setups.items()):
            if s.ob.symbol!=symbol:
                continue
            if (s.last_m15==m15[-1].timestamp and s.expires>stamp
                    and score_gate(scores.get(s.ob.direction),s.ob.score)):
                continue
            new=deepcopy(s)
            if not score_gate(scores.get(s.ob.direction),s.ob.score):
                new.invalidated=True
            else:
                try:
                    advance_setup(new,m15,stamp)
                except ValueError:
                    new.invalidated=True  # history gap cannot authorize an entry
            with self.store.transaction():
                self.store.save_setup(new)
            if new.invalidated or new.consumed==set(MODELS):
                self.setups.pop(key,None)
                for model in MODELS:
                    self.attempt.pop((key,model),None)
            else:
                self.setups[key]=new
        for model in MODELS:
            current=self.active[model].get(symbol)
            if current:
                trade_id,p=current
                if p.target_index>=2:
                    new=deepcopy(p)
                    new.trail(m15,stamp)
                    if new.stop!=p.stop:
                        with self.store.transaction():
                            self.store.save_trade(trade_id,model,symbol,new,None,self.marks.get(trade_id))
                            self.store.save_events(trade_id,stamp,[("TRAIL",new.stop)])
                        self.active[model][symbol]=(trade_id,new)
        self.ready.add(symbol)
        self.processed_bar[symbol]=marker
        self.blocked.pop(symbol,None)

    async def cycle(self,semaphore):
        stamp=int((await self.api.server_time())["serverTime"])
        self.clock_ok=abs(now_ms()-stamp)<=3000
        self.last_server_time=stamp
        if not self.clock_ok:
            raise RuntimeError("local clock differs from exchange by more than 3s")
        # No repeated REST calls for symbols/intervals that already have the last closed bar.
        await asyncio.gather(*(self.refresh(symbol,tf,stamp,semaphore)
            for symbol in self.markets for tf in TFS
            if len(self.rows.get((symbol,tf),[]))<50 or
               self.rows[(symbol,tf)][-1].timestamp!=expected(stamp,tf)))
        # A new boundary may arrive during a network batch; fail closed until catch-up.
        for symbol in self.markets:
            try:
                self.evaluate_symbol(symbol,stamp)
            except Exception as exc:
                self.ready.discard(symbol)
                self.blocked[symbol]=str(exc)
                LOG.exception("Analysis blocked %s",symbol)
            await asyncio.sleep(0)
        for key,s in list(self.setups.items()):
            if s.expires<=stamp:
                new=deepcopy(s)
                new.invalidated=True
                with self.store.transaction():
                    self.store.save_setup(new)
                self.setups.pop(key,None)
        if stamp-self.last_mark_save>=60_000:
            self.store.save_marks(self.marks)
            self.last_mark_save=stamp
        hour=stamp//HOUR*HOUR
        if hour!=self.last_snapshot:
            with self.store.transaction():
                for model in MODELS:
                    self.store.snapshot(model,hour,self.equity(model))
            self.last_snapshot=hour

    async def run(self):
        self.running=True
        self.api=ToobitClient()
        semaphore=asyncio.Semaphore(8)
        try:
            while self.running:
                try:
                    if not self.validated:
                        exchange=await self.api.exchange_info()
                        eligible={c["symbol"] for c in filter_crypto_contracts(exchange)}
                        if not self.market_set<=eligible:
                            raise ValueError("saved market universe contains unavailable contracts")
                        self.validated=True
                        self.ws=ToobitMarketWebSocket(lambda:list(self.markets),
                            self.on_message,self.connection,kline_topics=())
                        self.ws_task=asyncio.create_task(self.ws.run_forever())
                    await self.cycle(semaphore)
                    self.error=None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.error=str(exc)
                    self.clock_ok=False
                    LOG.exception("v0.980 cycle failed")
                await asyncio.sleep(5)
        finally:
            self.running=False
            self.connection(False)
            if self.ws_task:
                self.ws_task.cancel()
                await asyncio.gather(self.ws_task,return_exceptions=True)
            await self.api.close()
            self.store.save_marks(self.marks)

    def quote_display(self,symbol,stamp):
        q=self.quotes.get(symbol)
        last=self.prices.get(symbol)
        if last:
            return {"price":last[0],"stale":not self.connected or stamp-last[2]>5000,
                    "event_ms":last[1]}
        if q:
            return {"price":(q.bid+q.ask)/2,"stale":not q.valid(stamp),"event_ms":q.event_ms}
        return {"price":None,"stale":True,"event_ms":None}

    def trade_view(self,trade_id,model,symbol,p,closed_at,mark,stamp):
        q=self.quotes.get(symbol)
        return {"id":trade_id,"model":model,"symbol":symbol,"direction":p.plan.direction,
            "entry":p.plan.entry,"stop":p.stop,"targets":p.plan.targets,"margin":p.plan.margin,
            "risk":p.plan.risk,"remaining":p.remaining,"tp":p.target_index,"status":p.status,
            "opened_at":p.opened_at,"closed_at":closed_at,"realized":p.realized,
            "pnl":p.net(mark) if p.status=="ACTIVE" and mark is not None else p.realized,
            "mark":mark,"stale":p.status=="ACTIVE" and (q is None or not q.valid(stamp))}

    def view(self):
        stamp=now_ms()
        accounts={}
        active=[]
        for model in MODELS:
            stats=self.closed_stats[model]
            eq=self.equity(model)
            accounts[model]={**stats,"equity":eq,"pnl":eq-INITIAL,
                "win_rate":100*stats["wins"]/stats["trades"] if stats["trades"] else None,
                "profit_factor":stats["gross_profit"]/stats["gross_loss"] if stats["gross_loss"] else None,
                "active":len(self.active[model]),"reserved":sum(p.plan.margin for _,p in self.active[model].values())}
            for symbol,(trade_id,p) in self.active[model].items():
                active.append(self.trade_view(trade_id,model,symbol,p,None,self.marks.get(trade_id),stamp))
        signals=[{**asdict(s.ob),"retest":s.retest_at,"mss":s.mss_at,
                  "expires":s.expires,"consumed":sorted(s.consumed),
                  "direction_score":s.direction_score} for s in self.setups.values()]
        watch=[{"symbol":symbol,"ready":symbol in self.ready,
                "long":self.scores.get(symbol,{}).get("LONG"),
                "short":self.scores.get(symbol,{}).get("SHORT"),"reason":self.blocked.get(symbol),
                **self.quote_display(symbol,stamp)} for symbol in self.markets]
        return {"version":"0.980","paper_only":True,"real_orders":False,
                "entry_enabled":self.entry_enabled,"running":self.running,
                "validated":self.validated,"clock_ok":self.clock_ok,"connected":self.connected,
                "error":self.error,"ready":len(self.ready),"markets":len(self.markets),
                "fresh_books":sum(q.valid(stamp) for q in self.quotes.values()),
                "risk_margin_fraction":self.risk,"accounts":accounts,"active":active,
                "signals":signals,"watchlist":watch,"server_time":self.last_server_time,
                "rejections":dict(self.rejections)}
