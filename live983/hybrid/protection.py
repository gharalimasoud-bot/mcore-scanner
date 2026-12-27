"""Validate V2 fixed closing stops from the same reconciled account snapshot."""
from account import market,number


def fixed_stop(rows,symbol,side,contracts,trigger,*,available,old_id=None):
    if side not in ('LONG','SHORT') or number(contracts)<=0 or number(trigger)<=0:
        raise ValueError('invalid protection')
    if number(available)!=number(contracts):raise ValueError('reserved close quantity')
    matching=[r for r in rows if r.get('symbol')==market(symbol) and r.get('positionSide')==side
              and r.get('stopOrderType')!='TAKE_PROFIT']
    if len(matching)!=1:raise ValueError('missing or ambiguous stop')
    row=matching[0]
    if (row.get('status')!='ORDER_NEW' or row.get('stopOrderType')!='STOP_LOSS' or
        row.get('type')!='STOP_PROFIT_LOSS_MARKET' or row.get('stopType')!='FIXED_STOP' or
        row.get('side')!=('SELL' if side=='LONG' else 'BUY') or
        row.get('triggerBy')!='CONTRACT_PRICE' or
        number(row['origQty'])!=number(contracts) or number(row['stopPrice'])!=number(trigger) or
        not row.get('orderId') or not row.get('clientOrderId') or str(row.get('orderId'))==str(old_id)):
        raise ValueError('unverified protective stop')
    return str(row['orderId']),str(row['clientOrderId'])


def amendment(symbol,side,old_contracts,contracts,old,new,order_id):
    # A partial TP can require a smaller stop without a tighter price.
    market(symbol)
    if side not in ('LONG','SHORT') or not order_id:raise ValueError('unidentified stop')
    delta=(1 if side=='LONG' else -1)*(number(new)-number(old))
    if (not 0<number(contracts)<=number(old_contracts) or min(number(old),number(new))<=0 or
        delta<0 or (delta==0 and number(contracts)==number(old_contracts))):
        raise ValueError('unsafe update')
    return 'POST','/api/v2/futures/algo-order/update',dict(
        type='STOP_PROFIT_LOSS',category='USDT',executionType='MARKET',triggerBy='CONTRACT_PRICE',
        stopPrice=format(number(new),'f'),quantity=format(number(contracts),'f'),orderId=str(order_id))
