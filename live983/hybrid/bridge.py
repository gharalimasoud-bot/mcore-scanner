"""Live ledger boundary for the shared C2 rules. Does not own signal/quote feeds."""
import os
from account import market,number
from router import (Instrument,native,entry,fallback,validate_private_contract,
                    signal_price,route,targets,schedule)
from admission import hourly_validity,preview


def decision(session,db,setup,prior,book,clock,contract,spec_ms,active,risk_fraction,*,retry=None):
    """Draft an entry from an independent Live market store. Never infer a fill.

    'active' contains reconciled Live positions. The caller must pass the
    original admitted signal for an IOC retry and the latest executable quote.
    """
    now=clock()
    sym=market(setup['symbol'])
    if session.blocked or os.getenv('MCORE_TARGET_ENGINE')!='C2' or not native.ledger.NATIVE:
        raise PermissionError('admission disabled')
    if setup['status']!=native.PENDING or not 0<=now-spec_ms<1800000 or sym!=contract['symbol']:
        raise ValueError('setup or contract metadata')
    key=setup['ob_id']
    if db.execute("""SELECT 1 FROM native_retired_ob WHERE ob_id=?
        UNION ALL SELECT 1 FROM v093_trades WHERE ob_id=?""",(key,key)).fetchone():
        raise ValueError('consumed')
    if hourly_validity(db,setup,book[2]):raise ValueError('invalidated or gap')
    spec=Instrument(contract)
    if retry is None:
        top=native.entry_quote(setup,prior,book,now)
        if top is None:raise ValueError('no eligible crossing')
        signal=dict(setup,admitted=True,ts=book[2],bid=book[0],ask=book[1])
    else:
        if any(setup[k]!=retry[k] for k in ('ob_id','symbol','direction','entry','expires_at_ms')):
            raise ValueError('changed setup')
        signal=retry
        top=book[1 if signal['direction']=='LONG' else 0]
    key=str(key)+'-'+str(signal['ts'])
    role,price=signal_price(signal,book,now,spec.tick,retry=retry is not None)
    session.check_pending(sym)
    validate_private_contract(session.reader.get('/api/v1/futures/accountLeverage',symbol=sym),sym)
    rates=schedule(session.reader.rates(sym))
    balance=session.reader.funds()
    def plan(at):
        return preview(db,setup,float(at),book,clock(),risk_fraction,str(spec.tick),active,float(balance.equity))
    p=plan(top)
    if price!=number(top):p=plan(price)
    args=(signal,book,clock(),contract,balance,rates,p['slots'],active)
    order=entry(*args,retry=retry is not None)
    if retry is not None:
        _,original,_,_=session.journal.order(key)
        amount=min(number(order['quantity']),number(original['quantity']))
    else:amount=number(order['quantity'])
    # Never increase risk to satisfy minimums or silently discard a known TP.
    splits=list(targets(spec,sym,signal['direction'],amount,p['targets'],0,p['context']['dynamic']['barriers']))
    if not splits or len(splits)!=len(p['targets']):raise ValueError('unrepresentable TP ladder')
    if not native.quote_valid(book,clock()):raise ValueError('quote expired')
    request=(fallback(session.journal,key,*args) if retry is not None else session.journal.plan(key,order))
    return dict(key=key+('-ioc' if retry is not None else ''),signal=signal,request=request,projection=p)


def exit_decision(session,db,trade,opened_at,book,now,spec,position,available,stop,resting):
    """Project one book through Demo, then plan only the first unconfirmed step.

    Trade is a reconciled position, never a forecast. A TP projection cannot
    release capacity or ratchet the stop until fills are in the ledger.
    """
    from router import evaluate,demo,protective_action,tp_remainder
    from protection import amendment
    if number(position)<=0 or abs(number(trade.remaining_quantity)-number(position)*spec.mult)>spec.step/1000000:
        session.blocked=True
        raise ValueError('reconcile quantity')
    demo.specs[trade.symbol]=spec
    events=evaluate(db,trade,opened_at,book,now)
    if not events:return []
    event=events[0]
    sym,side,kind=trade.symbol,trade.direction,event['type']
    key=str(trade.trade_id)
    if kind in ('HARD_LOSS_25_PERCENT_MARGIN','STOP_LOSS'):
        session.blocked=True
        cancel=[]
        for k in resting.values():
            _,r,state,_=session.journal.order(k)
            if r['symbol']!=sym or r['positionSide']!=side:raise ValueError('reservation identity')
            if state in ('WORKING','PARTIAL'):cancel.append(session.journal.query(k,True))
            elif state not in ('CANCELED','EXPIRED','REJECTED','FILLED'):cancel.append(session.journal.query(k))
        if cancel:return cancel
        fields=protective_action(sym,side,position,available,0,True)
        return [session.journal.plan(key+'-protective',fields)]
    if kind=='STOP_UPDATED':
        return [amendment(sym,side,stop['origQty'],position,stop['stopPrice'],event['stop'],stop['orderId'])]
    if kind.startswith('TP'):
        k=resting[event['target_index']-1]
        _,r,state,_=session.journal.order(k)
        if r['symbol']!=sym or r['positionSide']!=side:raise ValueError('target identity')
        if state in ('WORKING','PARTIAL'):return [session.journal.query(k,True)]
        if state in ('CANCELED','EXPIRED','REJECTED'):
            req=tp_remainder(session.journal,k,available)
            return [req] if req else []
        return [session.journal.query(k)]
    raise ValueError('unrecognized execution event')
