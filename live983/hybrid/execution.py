"""Authenticated reconciliation, persistent intent tracking and sealed order transport."""
from decimal import Decimal
import http.client
import json
from account import KILL,market,number,ms
from router import ALGO,ORDER,Session,cid,bind_fill
from protection import fixed_stop
from wire import encode

TERMINAL={'CANCELED','EXPIRED','FILLED','REJECTED'}
STATES={**{s:s for s in TERMINAL},'NEW':'WORKING','PARTIALLY_FILLED':'PARTIAL'}


class Unresolved(RuntimeError):
    pass


def require_approval():
    # An owner-approved replacement policy is intentionally absent.
    # No environment flag, socket, HTTP endpoint or marker removal can arm this build.
    if KILL.exists():raise PermissionError('EXECUTION_LOCKED')
    raise PermissionError('NO_OWNER_AUTHORIZATION')


def validate(intent):
    verb,path,r=intent
    if r.get('category')!='USDT':raise ValueError('category')
    if path==ALGO+'/update':
        if (verb!='POST' or r.get('type')!='STOP_PROFIT_LOSS' or r.get('executionType')!='MARKET'
            or not r.get('orderId') or number(r['quantity'])<=0 or number(r['stopPrice'])<=0):
            raise ValueError('unsafe amendment')
        return
    market(r['symbol'])
    if path!=ORDER:raise ValueError('unknown order endpoint')
    if verb=='DELETE' and r.get('origClientOrderId','').startswith('mch'):return
    if verb!='POST' or not r.get('newClientOrderId','').startswith('mch'):
        raise ValueError('missing stored client id')
    if (number(r['quantity'])<=0 or r['side'] not in ('BUY','SELL') or
        r['positionSide'] not in ('LONG','SHORT') or 'valueQuantity' in r):raise ValueError('order')
    opening=(r['side']=='BUY')==(r['positionSide']=='LONG')
    if opening and (r['type']!='LIMIT' or r.get('slOrderType')!='MARKET' or
                    r.get('slTriggerBy')!='CONTRACT_PRICE' or number(r['stopLoss'])<=0):
        raise ValueError('unprotected entry')
    if r['type']=='LIMIT':
        allowed=('POST_ONLY','IOC') if opening else ('POST_ONLY',)
        if r['timeInForce'] not in allowed or number(r['price'])<=0:raise ValueError('limit')
    elif r['type']!='MARKET' or opening:raise ValueError('order type')


class Transport:
    """V2. Never retry a mutation on timeout, 429, disconnect or unexpected echo."""
    def __init__(self,reader):
        self.reader=reader

    def send(self,intent):
        method,path,fields=intent
        if method=='GET' and path in (ORDER,ALGO):
            return self.reader.order(fields['origClientOrderId'],path==ALGO)
        require_approval()
        validate(intent)
        method,path,body=encode(intent,self.reader.secret,ms())
        conn=http.client.HTTPSConnection('api.toobit.com',timeout=3)
        try:
            require_approval()
            conn.request(method,path+'?'+body.decode('ascii'),headers={'X-BB-APIKEY':self.reader.key})
            response=conn.getresponse()
            if response.status!=200:raise Unresolved()
            result=json.loads(response.read(1048576))
            if str(result['code'])!='200':raise Unresolved()
            row=result['data']
            if not row.get('orderId'):raise Unresolved()
            if path==ALGO+'/update':
                if str(row['orderId'])==str(fields['orderId']):raise Unresolved()
            elif row.get('clientOrderId')!=fields.get('newClientOrderId',fields.get('origClientOrderId')):
                raise Unresolved()
            return row
        except PermissionError:raise
        except Exception:raise Unresolved('reconcile before retry') from None
        finally:conn.close()


class Exchange:
    """One writer for a dedicated Live journal. All fills must be attributable."""
    def __init__(self,db,reader):
        self.session=Session(db,reader)
        self.session.broker=Transport(reader)
        self.db=db
        self.reader=reader
        self.j=self.session.journal
        db.executescript("""
        CREATE TABLE IF NOT EXISTS tracked(
            client TEXT PRIMARY KEY, logical TEXT UNIQUE, since_ms INTEGER, multiplier TEXT,
            order_id TEXT, UNIQUE(order_id));
        CREATE TABLE IF NOT EXISTS stop_binding(
            symbol TEXT,side TEXT,order_id TEXT UNIQUE,client TEXT UNIQUE,price TEXT,
            PRIMARY KEY(symbol,side));
        CREATE TABLE IF NOT EXISTS sent(
            action TEXT,identity TEXT,PRIMARY KEY(action,identity));
        """)

    def track(self,key,mult,start):
        self.j.order(key)
        if number(mult)<=0 or start<=0:raise ValueError('metadata')
        with self.db:
            self.db.execute('INSERT INTO tracked VALUES(?,?,?,?,NULL)',(cid(key),key,start,str(mult)))

    def submit(self,key,intent):
        verb,path,row=intent
        validate(intent)
        ident=cid(key)
        if verb=='POST' and path==ORDER:
            _,record,state,_=self.j.order(key)
            if state!='PLANNED' or row!=record:raise ValueError('not a planned request')
        elif verb=='DELETE':
            if row['origClientOrderId']!=ident or self.j.order(key)[2]!='CANCELLING':
                raise ValueError('unexpected cancellation')
        elif path==ALGO+'/update':
            ident=str(row['orderId'])
            if not self.db.execute('SELECT 1 FROM stop_binding WHERE order_id=?',(ident,)).fetchone():
                raise ValueError('untracked protection')
        if path==ORDER and not self.db.execute('SELECT 1 FROM tracked WHERE client=?',(ident,)).fetchone():
            raise ValueError('untracked intent')
        require_approval()
        with self.db:
            self.db.execute('INSERT INTO sent VALUES(?,?)',(verb+path,ident))
        self.session.blocked=True
        return self.session.dispatch(intent)

    def sync_order(self,key):
        self.session.blocked=True
        client=cid(key)
        since,mult,order_id=self.db.execute('SELECT since_ms,multiplier,order_id FROM tracked WHERE client=?',
                                            (client,)).fetchone()
        _,req,_,_=self.j.order(key)
        ack=self.reader.order(client)
        if (any(ack.get(k)!=req[k] for k in ('symbol','side','positionSide')) or
            ack.get('clientOrderId')!=client or not ack.get('orderId') or
            number(ack['origQty'])!=number(req['quantity']) or
            (order_id and str(ack['orderId'])!=order_id)):raise Unresolved('identity')
        with self.db:
            self.db.execute('UPDATE tracked SET order_id=? WHERE client=?',(str(ack['orderId']),client))
        state=STATES.get(ack['status'])
        total=number(ack['executedQty'])
        if state is None:raise Unresolved('unknown status')
        if total!=self.j.done(key):
            rows=self.reader.fills(req['symbol'],since)
            for x in rows:
                if str(x['orderId'])==str(ack['orderId']):
                    self.j.fill(key,bind_fill(x,ack),mult)
        if self.j.done(key)!=total:raise Unresolved('missing fill')
        self.j.ack(key,client,state,total)
        return ack

    def bind_protection(self,symbol,side,position,available,trigger,rows,*,replacement=False):
        self.session.blocked=True
        old=self.db.execute('SELECT order_id,client,price FROM stop_binding WHERE symbol=? AND side=?',
                            (symbol,side)).fetchone()
        if replacement and not old:raise Unresolved('unknown prior stop')
        if replacement and (number(trigger)-number(old[2]))*(1 if side=='LONG' else -1)<0:
            raise Unresolved('looser replacement')
        binding=fixed_stop(rows,symbol,side,position,trigger,available=available,
                           old_id=old[0] if replacement else None)
        if old and not replacement and (binding!=old[:2] or number(trigger)!=number(old[2])):
            raise Unresolved('unexpected stop change')
        with self.db:
            self.db.execute("""INSERT INTO stop_binding VALUES(?,?,?,?,?)
                ON CONFLICT(symbol,side) DO UPDATE SET order_id=excluded.order_id,
                client=excluded.client,price=excluded.price""",(symbol,side,*binding,str(trigger)))
        return binding

    def recover(self,*,stream_ok):
        self.session.blocked=True
        if stream_ok is not True:return False
        for key, in self.db.execute("""SELECT logical FROM tracked JOIN routes ON tracked.client=routes.id
                    WHERE state NOT IN ('CANCELED','EXPIRED','FILLED','REJECTED')""").fetchall():
            self.sync_order(key)
        _,positions,regular,algos=self.reader.snapshot()
        if regular or len(algos)!=len(positions):return False
        confirmed=[]
        for p in positions:
            symbol,side=market(p['symbol']),p['side']
            saved=self.db.execute('SELECT price FROM stop_binding WHERE symbol=? AND side=?',
                                  (symbol,side)).fetchone()
            if saved is None:return False
            self.bind_protection(symbol,side,p['position'],p['available'],saved[0],algos)
            confirmed.append((symbol,side,p['position'],[],p['position']))
        return self.session.recover({},confirmed,stream_ok=True)

    def entry_cost(self,key):
        qty=gross=fee=Decimal(0)
        for units,price,cost in self.db.execute('SELECT units,price,fee FROM trades WHERE client=?',(cid(key),)):
            qty+=number(units)
            gross+=number(units)*number(price)
            fee+=number(cost)
        if qty<=0:raise Unresolved('no fill')
        return dict(units=qty,price=gross/qty,entry_rate=fee/gross,fees=fee)
