"""Broker-side decisions for a locked Live build. No network or unlock inputs.

The caller supplies admitted signals, account snapshots, exchange acknowledgements
and actual fills. Intents are never treated as filled orders.
"""
import hashlib
import json
import sqlite3
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from copy import deepcopy
from account import Balance, number, market, schedule
from app import demo
from app.exchange.toobit import is_crypto_usdt_contract
from app.trading import dynamic, native_execution as native
from app.trading.paper_risk import MAX_POSITIONS, slot_allocation
from app.trading.demo_sizing import Instrument

ORDER='/api/v2/futures/order'
ALGO='/api/v2/futures/algo-order'


def cid(key):
    return 'mch'+hashlib.sha256(key.encode()).hexdigest()[:26]


def cap(symbol,side,intervals,positions):
    if side not in ('LONG','SHORT') or any(p['symbol']==symbol for p in positions):
        raise ValueError('occupied')
    if any(intervals[k].get('status')!='VALID' for k in ('1h','4h','1d')):
        raise ValueError('missing alignment')
    used=[p for p in positions if not native.ledger.native_capacity_released(
        p['direction'],p['entry_price'],p['stop_loss'],p['target_index'])]
    if len(used)>=MAX_POSITIONS or sum(p['direction']==side for p in used)>=slot_allocation(intervals)[side.lower()+'_slots']:
        raise ValueError('direction capacity')


def route(side,tick,bid,ask):
    b,a=map(number,(bid,ask))
    if side not in ('LONG','SHORT') or not (0<b<a) or b%tick or a%tick:raise ValueError('book')
    if a-b==tick:return 'taker',a if side=='LONG' else b
    return 'maker',number(demo.inside(b,a,tick,side=='LONG'))


def signal_price(signal,book,now,tick,*,retry=False):
    """Retry only after a confirmed cancellation with zero cumulative fill."""
    b,a,t,received=book
    side=signal['direction']
    start=signal['ts']
    if (signal.get('admitted') is not True or not native.quote_valid(book,now)
            or not start<=t<=now<=start+15000 or now>=signal['expires_at_ms']
            or now//900000!=start//900000 or signal['native_confirmation_cursor_ms']!=start//900000*900000-900000):
        raise ValueError('stale or invalid setup')
    role,px=route(side,tick,b,a)
    long=side=='LONG'
    s=1 if long else -1
    top=number(a if long else b)
    if s*(top-number(signal['entry']))<=0:
        edge=signal.get('ob_low' if long else 'ob_high')
        if (not retry or edge is None or s*(top-number(edge))<=0 or
            s*(number(signal['ask' if long else 'bid'])-number(signal['entry']))<=0):
            raise ValueError('OB')
    if retry:
        return 'taker',top
    if (b,a,t)!=(signal['bid'],signal['ask'],start):raise ValueError('different crossing')
    return role,px


def sizing(spec,px,balance,rates,now):
    rates=schedule(rates)
    _,maximum=balance.budget(now,max(rates['openMakerFee'],rates['openTakerFee'])+rates['closeTakerFee'])
    units,reason=spec.size(balance.equity,px)
    if reason or units*px>maximum:raise ValueError(reason or 'notional')
    return units/spec.mult


def close_spec(symbol,side,qty,available):
    qty=number(qty)
    if side not in ('LONG','SHORT') or not 0<qty<=number(available):raise ValueError('reverse risk')
    return dict(symbol=market(symbol),positionSide=side,side='SELL' if side=='LONG' else 'BUY',
                quantity=format(qty,'f'),category='USDT')


def catastrophic_stop(price,sign,tick,entry_fee_rate,exit_rate):
    # Backup at the net 25% margin loss threshold. The initial structural
    # stop remains locally candle-confirmed. Price gaps can still slip.
    p=number(price)
    raw=p*(sign+number(entry_fee_rate)-D(str(native.HARD_LOSS))/5)/(sign-number(exit_rate))
    return (raw/tick).to_integral_value(rounding=ROUND_CEILING if sign==1 else ROUND_FLOOR)*tick


def entry(signal,book,now,contract,balance,rates,intervals,positions,*,retry=False):
    symbol=market(signal['symbol'])
    if contract['symbol']!=symbol or not is_crypto_usdt_contract(contract):raise ValueError('instrument')
    cap(symbol,signal['direction'],intervals,positions)
    spec=Instrument(contract)
    role,px=signal_price(signal,book,now,spec.tick,retry=retry)
    contracts=sizing(spec,px,balance,rates,now)
    # A marketable IOC limit constrains an aggressive order to the quoted
    # price. An unfilled remainder cannot rest or chase the market.
    long=signal['direction']=='LONG'
    rates=schedule(rates)
    sl=catastrophic_stop(px,1 if long else -1,spec.tick,rates['openMakerFee' if role=='maker' else 'openTakerFee'],rates['closeTakerFee'])
    if not sl>0 or (sl>=number(book[0]) if long else sl<=number(book[1])):raise ValueError('stop grid')
    return dict(symbol=symbol,side='BUY' if long else 'SELL',positionSide=signal['direction'],
                type='LIMIT',price=format(px,'f'),quantity=format(contracts,'f'),category='USDT',
                timeInForce='POST_ONLY' if role=='maker' else 'IOC',
                stopLoss=format(sl,'f'),slOrderType='MARKET',slTriggerBy='CONTRACT_PRICE')


def targets(spec,symbol,side,contracts,prices,index,barriers):
    # Mirror Demo's floor-to-lot 50/75% splits on remaining units.
    remaining=number(contracts)*spec.mult
    if remaining<=0 or remaining%spec.step:raise ValueError('position grid')
    sign=1 if side=='LONG' else -1
    for i in range(index,len(prices)):
        p=number(prices[i])
        if i and sign*(p-number(prices[i-1]))<=0:raise ValueError('target order')
        fraction=D(str(dynamic.partial(prices,i,sign,barriers)))
        units=(remaining*fraction//spec.step)*spec.step
        if not 0<units<remaining or spec.validate(units,p) or spec.validate(remaining-units,p):break
        row=close_spec(symbol,side,units/spec.mult,remaining/spec.mult)
        yield i,dict(row,type='LIMIT',timeInForce='POST_ONLY',price=format(p,'f'))
        remaining-=units


def evaluate(db,trade,opened_at,book,now):
    """Use the exact Demo rules on a disposable projection. No ledger writes."""
    if not native.quote_valid(book,now):return []
    scratch=deepcopy(trade)
    confirmed=native.confirmed_stop_close(db,scratch,opened_at,book[2])
    return native.execute_quote(scratch,book,now,confirmed)


class Journal:
    """Write-ahead idempotency, actual fills and terminal reconciliation.

    Persist only local identifiers and order fields. Never replay a send on restart.
    """
    def __init__(self,db):
        self.db=db
        db.executescript("""
        CREATE TABLE IF NOT EXISTS routes(
          id TEXT PRIMARY KEY, path TEXT, request TEXT, state TEXT, executed TEXT);
        CREATE TABLE IF NOT EXISTS trades(
          symbol TEXT,id TEXT,client TEXT,contracts TEXT,units TEXT,price TEXT,
          maker INTEGER,fee TEXT,pnl TEXT, PRIMARY KEY(symbol,id));
        CREATE TABLE IF NOT EXISTS exit_links(
          client TEXT PRIMARY KEY,parent TEXT NOT NULL,reason TEXT NOT NULL);
        CREATE VIEW IF NOT EXISTS exit_fills AS
          SELECT coalesce(l.parent,t.client) AS target,t.client,t.symbol,t.id,t.contracts,
                 t.units,t.price,t.maker,t.fee,t.pnl,
                 CASE WHEN t.maker THEN 'exchange_maker'
                      WHEN l.reason IS NOT NULL THEN l.reason
                      WHEN json_extract(r.request,'$.timeInForce')='POST_ONLY' THEN 'exchange_taker_on_post_only'
                      WHEN json_extract(r.request,'$.type')='MARKET' THEN 'protective_market'
                      ELSE 'exchange_taker' END AS reason
          FROM trades t JOIN routes r ON t.client=r.id LEFT JOIN exit_links l ON l.client=t.client
          WHERE (json_extract(r.request,'$.positionSide')='LONG')=(json_extract(r.request,'$.side')='SELL');
        UPDATE routes SET state='UNKNOWN' WHERE state IN ('PLANNED','CANCELLING','WORKING','PARTIAL');
        """)

    def plan(self,key,data,path=ORDER,*,remainder_of=None):
        if path not in (ORDER,ALGO):raise ValueError('path')
        ident=cid(key)
        market(data['symbol'])
        if number(data['quantity'])<=0:raise ValueError('quantity')
        if data['positionSide'] not in ('LONG','SHORT') or data['side'] not in ('BUY','SELL'):
            raise ValueError('side')
        opening=(data['side']=='BUY')==(data['positionSide']=='LONG')
        if opening and (path!=ORDER or data.get('slOrderType')!='MARKET' or number(data['stopLoss'])<=0):
            raise ValueError('missing attached protection')
        row=dict(data,newClientOrderId=ident)
        with self.db:
            self.db.execute("INSERT INTO routes VALUES(?,?,?,'PLANNED','0')",(ident,path,json.dumps(row)))
            if remainder_of is not None:
                _,parent,state,executed=self.order(remainder_of)
                if (opening or parent.get('timeInForce')!='POST_ONLY' or
                    any(parent[k]!=row[k] for k in ('symbol','side','positionSide')) or
                    self.replacement(remainder_of)!=number(row['quantity'])):
                    raise ValueError('unverified TP remainder')
                reason='partial_remainder' if executed else 'unfilled_'+state.lower()
                self.db.execute('INSERT INTO exit_links VALUES(?,?,?)',(ident,cid(remainder_of),reason))
        return 'POST',path,row

    def order(self,key):
        row=self.db.execute("SELECT path,request,state,executed FROM routes WHERE id=?",(cid(key),)).fetchone()
        if row is None:raise ValueError('unknown intent')
        return row[0],json.loads(row[1]),row[2],number(row[3])

    def query(self,key,cancel=False):
        path,r,state,_=self.order(key)
        if cancel:
            if state not in ('WORKING','PARTIAL'):raise ValueError('reconcile first')
            with self.db:
                self.db.execute("UPDATE routes SET state='CANCELLING' WHERE id=?",(cid(key),))
        return ('DELETE' if cancel else 'GET'),path,dict(symbol=r['symbol'],origClientOrderId=cid(key),category='USDT')

    def ack(self,key,client_id,state,executed):
        path,r,old,prior=self.order(key)
        done=number(executed)
        if (client_id!=cid(key) or not prior<=done<=number(r['quantity']) or
            state not in ('WORKING','PARTIAL','FILLED','CANCELED','EXPIRED','REJECTED','UNKNOWN') or
            (state in ('WORKING','REJECTED') and done!=0) or
            (state=='PARTIAL' and not 0<done<number(r['quantity'])) or
            (state=='FILLED' and done!=number(r['quantity'])) or
            (old in ('FILLED','CANCELED','EXPIRED','REJECTED') and (state!=old or done!=prior))):
            raise ValueError('ambiguous acknowledgement')
        with self.db:self.db.execute('UPDATE routes SET state=?,executed=? WHERE id=?',(state,str(done),cid(key)))

    def fill(self,key,x,mult):
        _,r,_,_=self.order(key)
        if (x['clientOrderId']!=cid(key) or any(x[k]!=r[k] for k in ('symbol','side','positionSide'))
            or type(x['isMaker']) is not bool or x['commissionAsset']!='USDT'):
            raise ValueError('foreign or ambiguous fill')
        qty,px=number(x['qty']),number(x['price'])
        if min(qty,px,number(mult))<=0:raise ValueError('invalid fill')
        fee=number(x['commission'])-number(x.get('makerRebate',0))
        values=(x['symbol'],str(x['id']),cid(key),str(qty),str(qty*number(mult)),str(px),
                int(x['isMaker']),str(fee),str(number(x['realizedPnl'])))
        with self.db:
            prev=self.db.execute('SELECT * FROM trades WHERE symbol=? AND id=?',values[:2]).fetchone()
            if prev:
                if tuple(prev)!=values:raise ValueError('conflicting fill')
                return False
            if self.done(key)+qty>number(r['quantity']):raise ValueError('overfill')
            self.db.execute('INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?)',values)
        return True

    def done(self,key):
        return sum((number(v) for v, in self.db.execute('SELECT contracts FROM trades WHERE client=?',(cid(key),))),D(0))

    def replacement(self,key):
        _,r,state,executed=self.order(key)
        if state not in ('CANCELED','EXPIRED','REJECTED') or executed!=self.done(key):
            raise ValueError('cancel or fill unresolved')
        return number(r['quantity'])-executed

    def exit_cost(self,key):
        """One resting TP plus any confirmed fallback. Never infer a fill from quotes."""
        rows=self.db.execute('SELECT units,maker,fee,reason FROM exit_fills WHERE target=?',(cid(key),))
        out=dict(maker_qty=D(0),taker_qty=D(0),maker_fee=D(0),taker_fee=D(0),reasons=[])
        for units,maker,fee,reason in rows:
            role='maker' if maker else 'taker'
            out[role+'_qty']+=number(units)
            out[role+'_fee']+=number(fee)
            out['reasons'].append(reason)
        return out

    def totals(self):
        maker=taker=net=D(0)
        for role,fee,pnl in self.db.execute('SELECT maker,fee,pnl FROM trades'):
            if role:maker+=number(fee)
            else:taker+=number(fee)
            net+=number(pnl)-number(fee)
        return maker,taker,net


class LockedBroker:
    """The only installed transport. No network, kill switch or flag can arm it."""
    def send(self,*args,**kwargs):
        raise PermissionError('EXECUTION_LOCKED')


def fallback(journal,key,signal,book,now,contract,balance,rates,intervals,positions):
    _,r,_,_=journal.order(key)
    remaining=journal.replacement(key)
    if (r['timeInForce']!='POST_ONLY' or r['symbol']!=signal['symbol'] or
        r['positionSide']!=signal['direction'] or journal.done(key) or
        r['side']!=('BUY' if r['positionSide']=='LONG' else 'SELL')):
        raise ValueError('no entry retry')
    order=entry(signal,book,now,contract,balance,rates,intervals,positions,retry=True)
    order['quantity']=format(min(remaining,number(order['quantity'])),'f')
    spec=Instrument(contract)
    if spec.validate(number(order['quantity'])*spec.mult,number(order['price'])):raise ValueError('retry grid')
    return journal.plan(key+'-ioc',order)


def protective_action(symbol,side,position,available,covered,triggered):
    """No over-close. Cancel reservations first when available is insufficient."""
    position,available,covered=map(number,(position,available,covered))
    if not 0<=available<=position or not 0<=covered<=position:raise ValueError('reconcile')
    if not position or (not triggered and covered==position):return None
    if available!=position:raise ValueError('cancel reserved exits and reconcile')
    return dict(close_spec(symbol,side,position,available),type='MARKET')


def tp_remainder(journal,key,available):
    left=journal.replacement(key)
    _,r,_,_=journal.order(key)
    if r['side']!=('SELL' if r['positionSide']=='LONG' else 'BUY'):raise ValueError('not an exit')
    if not left:return None
    return journal.plan(key+'-remainder',dict(close_spec(r['symbol'],r['positionSide'],left,available),type='MARKET'),remainder_of=key)


def reconcile_position(symbol,side,position,orders,coverage):
    """Check all quantities in contracts, including close reservations."""
    market(symbol)
    if side not in ('LONG','SHORT'):raise ValueError('side')
    position=number(position)
    closing='SELL' if side=='LONG' else 'BUY'
    reserved=D(0)
    for r in orders:
        if r['symbol']!=symbol or r['positionSide']!=side or r['side']!=closing:
            raise ValueError('unexpected reservation')
        left=number(r['origQty'])-number(r['executedQty'])
        if left<0 or number(r['executedQty'])<0:raise ValueError('bad remaining size')
        reserved+=left
    if reserved>position:raise ValueError('over-reserved')
    if number(coverage)!=position:raise ValueError('unprotected')
    return position-reserved


def bind_fill(response,receipt):
    # Toobit v2 user-trades identifies fills by orderId, not clientOrderId.
    if not receipt.get('orderId') or str(response['orderId'])!=str(receipt['orderId']):
        raise ValueError('unmatched execution')
    return dict(response,clientOrderId=receipt['clientOrderId'])


def reconcile_start(journal,receipts):
    """A missing response is never proof a timed-out order did not execute."""
    unresolved=[]
    rows=journal.db.execute("SELECT id,request,state,executed FROM routes").fetchall()
    if set(receipts)-{r[0] for r in rows}:raise ValueError('foreign order')
    for ident,raw,state,previous in rows:
        request=json.loads(raw)
        verified=sum((number(q) for q, in journal.db.execute('SELECT contracts FROM trades WHERE client=?',(ident,))),D(0))
        row=receipts.get(ident)
        if not row:
            if state not in ('FILLED','CANCELED','EXPIRED','REJECTED') or verified!=number(previous):unresolved.append(ident)
            continue
        if row.get('clientOrderId')!=ident or any(row.get(k)!=request[k] for k in ('symbol','side','positionSide')):
            raise ValueError('identity conflict')
        done=number(row['executedQty'])
        status=row['status']
        if (done<number(previous) or (status=='REJECTED' and done) or
            (state in ('FILLED','CANCELED','EXPIRED','REJECTED') and (state!=status or done!=number(previous)))):
            raise ValueError('conflicting recovery')
        if (done!=verified or status not in ('FILLED','CANCELED','EXPIRED','REJECTED') or
            done<0 or done>number(request['quantity']) or (status=='FILLED' and done!=number(request['quantity']))):
            unresolved.append(ident)
            continue
        with journal.db:
            journal.db.execute('UPDATE routes SET state=?,executed=? WHERE id=?',(status,str(done),ident))
    return unresolved


def validate_private_contract(rows,symbol):
    matched=[x for x in rows if x['symbolId']==symbol]
    if len(matched)!=1 or number(matched[0]['leverage'])!=5 or matched[0]['marginType']!='ISOLATED':
        raise ValueError('unverified margin mode')


class Session:
    """Locked execution boundary. No constructor accepts a network order client."""
    def __init__(self,db,reader):
        self.reader=reader
        self.journal=Journal(db)
        self.broker=LockedBroker()
        self.blocked=True

    def recover(self,receipts,positions,*,stream_ok):
        self.blocked=True
        unknown=reconcile_start(self.journal,receipts)
        expected={}
        for raw,q in self.journal.db.execute('SELECT request,contracts FROM routes JOIN trades ON routes.id=trades.client'):
            r=json.loads(raw)
            direction=(r['side']=='BUY')==(r['positionSide']=='LONG')
            k=(r['symbol'],r['positionSide'])
            expected[k]=expected.get(k,D(0))+number(q)*(1 if direction else -1)
        actual={}
        for symbol,side,amount,orders,coverage in positions:
            if (symbol,side) in actual or number(amount)<=0:raise ValueError('unexpected position')
            actual[(symbol,side)]=number(amount)
            reconcile_position(symbol,side,amount,orders,coverage)
            if orders:return False
        if actual!={k:v for k,v in expected.items() if v}:return False
        if stream_ok is not True or unknown:return False
        self.blocked=False
        return True

    def check_pending(self,symbol):
        # Serialize new entries while any prior opening is unresolved. A
        # cancellation request alone never releases margin or a slot.
        for raw,state in self.journal.db.execute(
                "SELECT request,state FROM routes WHERE state NOT IN ('FILLED','CANCELED','EXPIRED','REJECTED')"):
            r=json.loads(raw)
            if (state=='UNKNOWN' or (r['side']=='BUY')==(r['positionSide']=='LONG')
                or r['symbol']==symbol and state=='CANCELLING'):
                raise ValueError('pending order')

    def draft(self,signal,book,now,contract,intervals,positions,*,key,retry=False):
        if self.blocked:raise PermissionError('recovery incomplete')
        sym=market(signal['symbol'])
        self.check_pending(sym)
        validate_private_contract(self.reader.get('/api/v1/futures/accountLeverage',symbol=sym),sym)
        rates=self.reader.rates(sym)
        balance=self.reader.funds()
        args=(signal,book,now(),contract,balance,rates,intervals,positions)
        if retry:return fallback(self.journal,key,*args)
        fields=entry(*args)
        return self.journal.plan(key,fields)

    def confirm_entry(self,key,receipt,fill,mult,*,position,available,stops):
        from protection import fixed_stop
        _,r,_,_=self.journal.order(key)
        try:
            stop=fixed_stop(stops,r['symbol'],r['positionSide'],position,r['stopLoss'],available=available)
        except (ValueError,TypeError,KeyError,ArithmeticError):
            stop=None
            self.blocked=True
        actions=self.verify_after_fill(key,receipt,fill,mult,position=position,
                                       available=available,covered=position if stop else 0)
        return stop,actions

    def verify_after_fill(self,key,receipt,fill,mult,*,position,available,covered):
        """Cancel resting remainder after a partial. Do not retry a partial as taker."""
        _,r,_,_=self.journal.order(key)
        execution=bind_fill(fill,receipt)
        if not self.journal.fill(key,execution,mult):
            if number(covered)!=number(position) or number(position)!=self.journal.done(key):self.blocked=True
            return []
        qty=self.journal.done(key)
        partial=qty<number(r['quantity'])
        self.journal.ack(key,execution['clientOrderId'],'PARTIAL' if partial else 'FILLED',qty)
        cmds=[]
        if partial:cmds.append(self.journal.query(key,cancel=True))
        if number(position)!=qty or number(covered)!=qty or partial:
            self.blocked=True
        if number(position)!=qty:raise ValueError('unreconciled position')
        emergency=protective_action(r['symbol'],r['positionSide'],position,available,covered,False)
        if emergency:cmds.append(self.journal.plan(key+'-unprotected',emergency))
        return cmds

    def stage_targets(self,key,spec,symbol,side,contracts,prices,index,barriers,coverage,available):
        if self.blocked or number(coverage)!=number(contracts) or number(available)!=number(contracts):
            raise PermissionError('verify protection and reservations')
        for raw, in self.journal.db.execute(
                "SELECT request FROM routes WHERE state NOT IN ('FILLED','CANCELED','EXPIRED','REJECTED')"):
            if json.loads(raw)['symbol']==symbol:raise ValueError('reconcile previous reservations')
        rows=list(targets(spec,symbol,side,contracts,prices,index,barriers))
        if not rows or len(rows)!=len(prices)-index:raise ValueError('unrepresentable TP ladder')
        return [self.journal.plan(key+'-tp'+str(i+1),fields) for i,fields in rows]

    def dispatch(self,request):
        return self.broker.send(request)
