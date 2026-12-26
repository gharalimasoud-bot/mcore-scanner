"""Offline risk decisions using current strategy data and actual fill accounting."""
from decimal import Decimal as D
from types import SimpleNamespace
import parity
from adapter import breakeven,plan

def account(closed,unrealized,funding,utc_open,peak,capital=D('30')):
    # The exchange wallet and its deposits never enter this calculation.
    equity=capital+closed+unrealized+funding
    if peak<=0 or utc_open<=0:raise ValueError('account baseline')
    return dict(equity=equity,daily_loss=max(D(0),1-equity/utc_open),
                drawdown=max(D(0),1-equity/peak))

class Risk:
    def __init__(self,sym,side,entry,initial,edge,stamp,tick,units,fee,rate):
        self.sign=parity.sign_of(side)
        self.initial=initial
        self.edge=edge
        self.stamp=stamp
        self.t=SimpleNamespace(symbol=sym,direction=side,entry=float(entry),stop=float(initial),
                 stop_updates=[],price_tick=str(tick),targets=[],target_index=0)
        self.rate=rate
        self.units=units
        self.entry=entry
        self.fee=fee
        self.margin=entry*units/5
        self.risk=fee+units*(self.sign*(entry-initial)+initial*rate)
        if self.risk<=0 or side not in ('LONG','SHORT'):raise ValueError('risk')

    def target_filled(self,index,prices,swings,stamp):
        t=self.t
        if index!=t.target_index+1 or index>len(prices):raise ValueError('out of sequence')
        t.targets=list(map(float,prices))
        t.target_index=index
        if index==1:
            raw=breakeven(self.entry,self.sign,self.fee/self.units,self.rate)
            be=parity.round_exit_price(float(raw),-self.sign,t.price_tick)
            return parity._tighten(t,be,stamp,'native_tp1_fee_adjusted_entry')
        if index>=3:return parity.tighten(t,stamp,swings)

    def evaluate(self,db,bid,ask,stamp,units,realized,targets):
        t=self.t
        price=bid if self.sign==1 else ask
        net=realized+units*((price-self.entry)*self.sign-price*self.rate)
        if net<=-D(str(parity.HARD_LOSS))*self.margin:return 'hard'
        if parity.live_ob_stop(t):
            if stamp>t.stop_updates[-1]['timestamp'] and self.sign*(price-D(str(t.stop)))<=0:return 'stop_hit'
        elif parity.confirmed_stop_close(db,t,self.stamp,stamp):return 'trail' if t.target_index>=3 else 'stop_hit'
        if not t.target_index and net>=self.risk/2 and self.edge is not None and self.sign*(price-self.edge)>0:
            if not targets or self.sign*(price-targets[0])<0:
                return parity._tighten(t,float(self.edge),stamp,parity.HALF_R_REASON)
        return None

class StreamState:
    def __init__(self):
        self.disconnect()
    def disconnect(self):
        self.connected=self.snapshot=False
        self.last=None
    def reconnect(self):
        self.disconnect()
        self.connected=True
    def restore(self,reconciled,protected,seq):
        if not self.connected or not reconciled or not protected:
            self.snapshot=False
            return
        self.last=seq
        self.snapshot=True
    def accept(self,seq,stamp,now):
        if not self.snapshot or not self.connected:return False
        if seq<=self.last:return False
        if seq!=self.last+1 or not 0<=now-stamp<=5000:
            self.snapshot=False
            return False
        self.last=seq
        return True
