"""Reconciled Live lifecycle. Never turn a plan or a projected TP into a fill."""
from account import market,number,ms
from bridge import decision,exit_decision
from execution import Exchange,Unresolved
from router import Instrument,native,protective_action,targets,cid
from protection import amendment


class Cycle:
    def __init__(self,journal,reader,market_db):
        self.venue=Exchange(journal,reader)
        self.session=self.venue.session
        self.market_db=market_db
        self.makers={}
        self.ready=False

    def disconnect(self):
        self.session.blocked=True
        self.ready=False

    def recover(self,stream_ok):
        self.disconnect()
        self.ready=self.venue.recover(stream_ok=stream_ok)
        return self.ready

    def open(self,setup,prior,book,contract,spec_ms,active,*,clock=ms,retry=None):
        if not self.ready:raise PermissionError('account not reconciled')
        ob=setup['ob_id']
        if retry is None and ob in self.makers:
            key,signal=self.makers[ob]
            _,_,state,done=self.venue.j.order(key)
            if state not in ('CANCELED','REJECTED','EXPIRED') or done or self.venue.j.done(key):
                raise Unresolved('maker not confirmed empty')
            if clock()<=signal['ts']+15000:
                retry=signal
            else:
                del self.makers[ob]
        plan=decision(self.session,self.market_db,setup,prior,book,clock,
                      contract,spec_ms,active,.25,retry=retry)
        self.venue.track(plan['key'],Instrument(contract).mult,book[2])
        if plan['request'][2]['timeInForce']=='POST_ONLY':
            self.makers[ob]=(plan['key'],dict(plan['signal']))
        else:
            self.makers.pop(ob,None)
        return plan

    def cancel(self,key):
        journal=self.venue.j
        _,_,state,_=journal.order(key)
        if state in ('WORKING','PARTIAL'):return journal.query(key,cancel=True)
        return journal.query(key)

    def verify_entry(self,key):
        """One REST reconciliation after a notice. A pending stop is never coverage."""
        self.disconnect()
        ack=self.venue.sync_order(key)
        _,r,state,done=self.venue.j.order(key)
        sym,side=r['symbol'],r['positionSide']
        if r['side']!=('BUY' if side=='LONG' else 'SELL'):raise Unresolved('expected entry')
        if not done:return None,[]
        _,positions,_,stops=self.venue.reader.snapshot()
        matches=[p for p in positions if p['symbol']==sym and p['side']==side]
        if len(matches)!=1 or number(matches[0]['position'])!=done:raise Unresolved('size discrepancy')
        p=matches[0]
        commands=[]
        if state=='PARTIAL':commands.append(self.cancel(key))
        try:
            self.venue.bind_protection(sym,side,done,p['available'],r['stopLoss'],stops)
        except (ValueError,TypeError,KeyError,ArithmeticError,Unresolved):
            fields=protective_action(sym,side,done,p['available'],0,True)
            commands.append(self.venue.j.plan(key+'-unprotected',fields))
            return None,commands
        if commands:return None,commands
        costs=self.venue.entry_cost(key)
        if number(p['avgPrice'])!=costs['price']:raise Unresolved('average price mismatch')
        return dict(costs,contracts=done,symbol=sym,direction=side),[]

    def projection(self,plan,confirmed,final_plan,tick):
        """Build from a fresh fill-price C2 plan. No pending quantity is booked."""
        _,r,state,done=self.venue.j.order(plan['key'])
        if (state not in ('FILLED','CANCELED','EXPIRED') or done!=confirmed['contracts']
                or confirmed['symbol']!=r['symbol'] or confirmed['direction']!=r['positionSide']):
            raise Unresolved('incomplete entry')
        p=confirmed['price']
        margin=confirmed['units']*p/5
        side=confirmed['direction']
        sign=native.sign_of(side)
        if (not native.ordered_targets(final_plan['targets'],float(p),sign)
            or sign*(p-number(final_plan['stop']))<=0):raise Unresolved('replan')
        t=native.structure.Trade(plan['key'],confirmed['symbol'],side,float(p),float(margin),5)
        t.initial_quantity=t.remaining_quantity=float(confirmed['units'])
        t.entry_rate=float(confirmed['entry_rate'])
        t.realized_pnl=-float(confirmed['fees'])
        t.price_tick=str(tick)
        t.ob_edge=plan['signal']['entry']
        t.initial_stop=t.stop=final_plan['stop']
        t.targets=list(final_plan['targets'])
        t.dynamic=final_plan['context']['dynamic']
        return t

    def quote(self,trade,opened_at,book,now,spec,position,available,stop,resting):
        return exit_decision(self.session,self.market_db,trade,opened_at,book,now,spec,
                             position,available,stop,resting)

    def confirm_exit(self,trade,key,spec,stop,*,new_stop=None):
        """Use contract quantity and realized amounts from the exchange, once per fill."""
        self.disconnect()
        self.venue.sync_order(key)
        _,r,state,done=self.venue.j.order(key)
        if (r['symbol']!=trade.symbol or r['positionSide']!=trade.direction or
            r['side']!=('SELL' if trade.direction=='LONG' else 'BUY')):raise Unresolved('wrong exit')
        if not done:return None
        _,positions,_,_=self.venue.reader.snapshot()
        rows=[p for p in positions if p['symbol']==trade.symbol and p['side']==trade.direction]
        if len(rows)>1:raise Unresolved('duplicate position')
        remaining=number(rows[0]['position']) if rows else number(0)
        if remaining<0 or remaining>number(stop['origQty']):raise Unresolved('remaining coverage')
        if remaining and number(rows[0]['available'])!=remaining:raise Unresolved('reconcile reservations')
        tracked=getattr(trade,'live_exits',{})
        previous=tracked.get(key,(number(0),number(0),number(0)))
        totals=list(self.venue.db.execute('SELECT contracts,pnl,fee FROM trades WHERE client=?',(cid(key),)))
        qty,pnl,fees=(sum((number(t[i]) for t in totals),number(0)) for i in range(3))
        if (qty!=done or qty<previous[0] or
            abs(number(trade.remaining_quantity)-(qty-previous[0]+remaining)*spec.mult)>spec.step/1000000):
            raise Unresolved('fill ledger mismatch')
        trade.remaining_quantity=float(remaining*spec.mult)
        trade.realized_pnl+=float(pnl-previous[1]-fees+previous[2])
        trade.exit_fees+=float(fees-previous[2])
        tracked[key]=(qty,pnl,fees)
        trade.live_exits=tracked
        if not remaining:return None
        price=number(stop['stopPrice']) if new_stop is None else number(new_stop)
        if remaining==number(stop['origQty']) and price==number(stop['stopPrice']):return None
        return amendment(trade.symbol,trade.direction,stop['origQty'],remaining,stop['stopPrice'],
                         price,stop['orderId'])
