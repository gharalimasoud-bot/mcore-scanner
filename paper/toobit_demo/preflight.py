"""Offline sizing and intent journal. No exchange writes or automatic retries."""
from decimal import Decimal as D, ROUND_DOWN
from pathlib import Path
import re

START=D('10000')
LEVERAGE=5
VERIFIED_CONTRACTS=frozenset()

def budget(equity):
    if not equity.is_finite() or equity<=0:
        raise ValueError('equity')
    margin=equity*D('.05')
    return margin,margin*LEVERAGE

def contracts(equity,price,multiplier,step,minimum,maximum):
    if not all(x.is_finite() and x>0 for x in (price,multiplier,step,minimum,maximum)):
        raise ValueError('specification')
    cap=budget(equity)[1]
    units=(cap/(price*multiplier*step)).to_integral_value(rounding=ROUND_DOWN)*step
    if not minimum<=units<=maximum or units*price*multiplier>cap:
        raise ValueError('lot limits')
    return units

def require_verified(symbol):
    if not re.fullmatch('TBV_[A-Z0-9]+-SWAP-TBV_USDT',symbol):
        raise PermissionError('non-demo')
    if Path('KILL').exists() or Path('EXECUTION_LOCK').exists() or symbol not in VERIFIED_CONTRACTS:
        raise PermissionError('locked or unverified')

def stage_once(db,client_id,symbol,quantity):
    require_verified(symbol)
    if not client_id or not quantity.is_finite() or quantity<=0:
        raise ValueError('invalid intent')
    with db:
        db.execute('create table if not exists pending(client_id text primary key,symbol text,quantity text)')
        db.execute('insert into pending values(?,?,?)',(client_id,symbol,str(quantity)))
