"""Offline v2 request planner. Deliberately has no order transport."""
import hashlib,hmac,json,sqlite3
from decimal import Decimal as D
from urllib.parse import urlencode
from sizing import budget, positive

ORDER='/api/v2/futures/order'
ALGO='/api/v2/futures/algo-order'
def signed(fields,secret,clock):
    query=urlencode(dict(fields,timestamp=clock,recvWindow=5000))
    return query+'&signature='+hmac.new(secret,query.encode(),hashlib.sha256).hexdigest()

def cid(key):
    return 'mc983'+hashlib.sha256(key.encode()).hexdigest()[:24]

def plan(key,symbol,position,kind,qty,price=None,available=None):
    if position not in ('LONG','SHORT'):raise ValueError('side')
    opening=kind=='entry'
    if not opening and (available is None or qty>available):raise ValueError('reverse risk')
    fields=dict(symbol=symbol,positionSide=position,quantity=format(positive(qty),'f'),
                newClientOrderId=cid(key),side='BUY' if opening==(position=='LONG') else 'SELL')
    path=ORDER
    if kind in ('entry','tp'):
        fields.update(type='LIMIT',price=format(positive(price),'f'),timeInForce='POST_ONLY')
    elif kind=='stop':
        path=ALGO
        fields.update(type='STOP_MARKET',stopPrice=format(positive(price),'f'),triggerBy='CONTRACT_PRICE')
    elif kind in ('hard','trail','emergency','stop_hit'):
        fields.update(type='MARKET')
    else: raise ValueError('kind')
    return 'POST',path,fields

def lookup(symbol,key,cancel=False,algo=False):
    return ('DELETE' if cancel else 'GET',ALGO if algo else ORDER,
            dict(symbol=symbol,origClientOrderId=cid(key)))

def gate(state,cfg):
    for k in ('authenticated','ip_verified','permissions','no_transfer','no_withdraw',
              'isolated','hedged','connected','fresh','clock_ok','reconciled','fees_known',
              'stops_valid','spec_valid','setup_valid','partials_exact'):
        if state.get(k) is not True:return k
    if state.get('kill',True):return 'KILL'
    if state.get('leverage')!=5:return 'LEVERAGE'
    if state.get('positions')!=0 or state.get('pending')!=0:return 'BUSY'
    if state['daily_loss']>=D(cfg['daily_loss_proposal']):return 'DAILY'
    if state['drawdown']>=D(cfg['drawdown_proposal']):return 'DRAWDOWN'
    if budget(state['equity'])[0]>state['available']:return 'MARGIN'
    return 'EXECUTION_LOCK'

def failure(code):
    if code in (418,429):return 'RATE_LIMIT'
    if code in (401,403):return 'AUTH_BLOCK'
    if code is None or code>=500 or code in (408,409):return 'UNKNOWN_RECONCILE'
    return 'REJECTED' if code>=300 else 'VERIFY_RESPONSE'

def protection(key,sym,side,actual,covered,stop,failed=False):
    if actual<0 or covered<0:raise ValueError('quantity')
    if not actual:return []
    if failed:
        return [plan(key+'-emergency',sym,side,'emergency',actual,available=actual)]
    if actual==covered:return []
    return [plan(key+'-cover',sym,side,'stop',actual,stop,actual)]

def replacement(key,sym,side,qty,old,new,order_id):
    if (new-old)*(1 if side=='LONG' else -1)<=0:raise ValueError('stop loosening')
    return 'POST',ALGO+'/update',dict(type='STOP',executionType='MARKET',orderId=order_id,quantity=format(positive(qty),'f'),
                            stopPrice=format(positive(new),'f'),newClientOrderId=cid(key))

class Journal:
    def __init__(self,db):
        self.db=db
        db.executescript("""
        CREATE TABLE IF NOT EXISTS intents(id TEXT PRIMARY KEY, state TEXT, slot INTEGER UNIQUE);
        CREATE TABLE IF NOT EXISTS fills(sym TEXT, id TEXT, maker INTEGER, qty TEXT, px TEXT,
          fee TEXT, realized TEXT, PRIMARY KEY(sym,id));
        UPDATE intents SET state='UNKNOWN' WHERE state IN ('PENDING','PARTIAL');
        """)
    def reserve(self,key):
        with self.db:
            self.db.execute("insert into intents values(?,'PENDING',1)",(cid(key),))
    def reconcile(self,key,exchange_status,position,covered):
        state='UNKNOWN'
        if position>0:state='PROTECTED' if covered==position else 'EMERGENCY'
        elif position==0 and exchange_status in ('CANCELED','EXPIRED','REJECTED','CLOSED'):
            state='DONE'
        with self.db:
            self.db.execute('update intents set state=?,slot=? where id=?',
                            (state,None if state=='DONE' else 1,cid(key)))
        return state
    def fill(self,x,mult):
        if x['commissionAsset']!='USDT' or type(x['isMaker']) is not bool:raise ValueError('unknown fees')
        fee=D(x['commission'])-D(x.get('makerRebate','0'))
        realized=D(x['realizedPnl'])
        if not (fee.is_finite() and realized.is_finite()):raise ValueError('accounting')
        row=(x['symbol'],x['id'],int(x['isMaker']),str(positive(x['qty'])*positive(mult)),
             str(positive(x['price'])),str(fee),str(realized))
        with self.db:
            return self.db.execute('insert or ignore into fills values(?,?,?,?,?,?,?)',row).rowcount
    def totals(self,taker_rate=None):
        qty=[D(0),D(0)]; fees=qty.copy(); net=volume=D(0)
        for maker,q,p,f,r in self.db.execute('select maker,qty,px,fee,realized from fills'):
            qty[maker]+=D(q)*D(p);fees[maker]+=D(f);net+=D(r)-D(f)
            if maker:volume+=D(q)*D(p)
        return dict(net=net,maker_fee=fees[1],taker_fee=fees[0],
                    maker_pct=100*qty[1]/sum(qty) if sum(qty) else None,
                    savings=volume*taker_rate-fees[1] if taker_rate is not None else None)

def breakeven(entry,sign,paid_per_unit,exit_rate):
    return (entry*sign+paid_per_unit)/(sign-exit_rate)

class OfflineLifecycle:
    """Exchange acknowledgements must be supplied explicitly. All outputs are intents only."""
    def __init__(self,journal,key,sym,side,instrument,entry,qty,stop):
        if side not in ('LONG','SHORT') or instrument.validate(qty,entry) or instrument.validate(qty,stop):
            raise ValueError('invalid plan')
        self.journal,self.key,self.sym,self.side,self.s=journal,key,sym,side,instrument
        self.entry,self.qty,self.stop=entry,qty,stop
        self.actual=self.covered=self.reserved=D(0)
        self.n=0
        self.blocked=True
        self.cancelled=False
        self.unknown=False

    def simulate(self,book,now,expires):
        bid,ask,stamp=book
        if not 0<bid<ask or not 0<=now-stamp<=5000 or now>=expires:raise ValueError('stale')
        if self.entry>=ask if self.side=='LONG' else self.entry<=bid:raise ValueError('POST_ONLY')
        self.journal.reserve(self.key)
        return plan(self.key,self.sym,self.side,'entry',self.qty/self.s.mult,self.entry)

    def invalidate(self):
        if self.cancelled:return []
        self.cancelled=True
        return [lookup(self.sym,self.key,True)]

    def timeout(self):
        self.unknown=self.blocked=True
        return lookup(self.sym,self.key)

    def entry_fill(self,x):
        if x['symbol']!=self.sym or x['positionSide']!=self.side or x['side']!=('BUY' if self.side=='LONG' else 'SELL'):
            raise ValueError('foreign fill')
        if not self.journal.fill(x,self.s.mult):return []
        self.actual+=positive(x['qty'])*self.s.mult
        self.n+=1
        self.blocked=True
        bad=self.actual>self.qty or not x['isMaker'] or self.s.validate(self.actual,self.stop)
        intents=protection(self.key+str(self.n),self.sym,self.side,self.actual/self.s.mult,
                           self.covered/self.s.mult,self.stop,bool(bad))
        if self.actual<self.qty or bad:intents+=self.invalidate()
        return intents

    def acknowledge(self,position,protected,remaining_open):
        self.covered=protected
        self.blocked=self.unknown or position!=self.actual or protected!=position or remaining_open or not position
        if protected<position:
            return protection(self.key+'-failure',self.sym,self.side,position/self.s.mult,
                              protected/self.s.mult,self.stop,True)
        return []

    def rest_tp(self,prices,index,barriers,bid,ask):
        from parity import partial
        if self.blocked or self.reserved or not 0<bid<ask:raise ValueError('reconcile')
        sign=1 if self.side=='LONG' else -1
        p=prices[index]
        if (p<=bid if sign==1 else p>=ask):raise ValueError('POST_ONLY')
        cut=self.actual*D(str(partial(prices,index,sign,barriers)))
        if self.s.validate(cut,p) or self.s.validate(self.actual-cut,self.stop):raise ValueError('partial')
        self.reserved=cut
        return plan(self.key+'-tp'+str(index),self.sym,self.side,'tp',cut/self.s.mult,p,self.actual/self.s.mult)

    def exit_fill(self,x):
        if x['symbol']!=self.sym or x['positionSide']!=self.side or x['side']!=('SELL' if self.side=='LONG' else 'BUY'):
            raise ValueError('foreign fill')
        if not self.journal.fill(x,self.s.mult):return
        self.blocked=True
        self.actual-=D(x['qty'])*self.s.mult
        self.reserved=max(D(0),self.reserved-D(x['qty'])*self.s.mult)
        if self.actual<0:raise ValueError('reconcile immediately')
