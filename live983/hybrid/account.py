"""One-shot private checks. Standard library only, no order transport or credential file."""
import getpass
import hashlib
import hmac
import http.client
import json
import os
import re
import resource
import sys
import time
from dataclasses import dataclass
from decimal import Decimal as D
from pathlib import Path
from urllib.parse import urlencode

KILL=Path('/etc/mcore-live983/KILL')
BAL='/api/v1/futures/balance'
POS='/api/v1/futures/positions'
LEV='/api/v1/futures/accountLeverage'
FEES='/api/v1/futures/commissionRate'
KEY='/api/v2/user/query-api'
OPEN='/api/v2/futures/open-orders'
ALGOS='/api/v2/futures/open-algo-orders'
RATES=('openMakerFee','openTakerFee','closeMakerFee','closeTakerFee')
def ms():return time.time_ns()//1000000

def number(x):
    v=D(str(x))
    if not v.is_finite():raise ValueError('nonfinite')
    return v

def market(symbol):
    if not re.fullmatch('[A-Z0-9]+-SWAP-USDT',symbol) or symbol.startswith('TBV'):
        raise ValueError('not linear USDT')
    return symbol

def usd(rows):
    matches=[r for r in rows if r['coin']=='USDT']
    if len(matches)!=1:raise ValueError('ambiguous asset')
    return matches[0]

@dataclass(frozen=True)
class Balance:
    stamp:int
    equity:D
    free:D
    used:D

    @classmethod
    def parse(cls,stamp,balances,positions):
        r=usd(balances)
        if number(r.get('coupon',0))!=0:
            raise ValueError('unverified bonus')
        wallet,free,pos,orders=[number(r[k]) for k in ('balance','availableBalance','positionMargin','orderMargin')]
        if min(wallet,free,pos,orders)<0:raise ValueError('negative balance')
        unrealized=D(0)
        seen=set()
        for row in positions:
            if not number(row['position']):continue
            key=(market(row['symbol']),row['side'])
            if key in seen or key[1] not in ('LONG','SHORT') or row['marginType']!='ISOLATED' or number(row['leverage'])!=5:
                raise ValueError('unexpected position')
            seen.add(key)
            unrealized+=number(row['unrealizedPnL'])
        if bool(seen)!=bool(pos) or number(r.get('crossUnRealizedPnl',0)):
            raise ValueError('inconsistent position margin')
        # Wallet already includes transfers, settled fees, realized PNL and funding.
        # Never add historical deposits or the Demo ledger to it.
        return cls(stamp,wallet+unrealized,free,pos+orders)

    def budget(self,now,fee):
        if not 0<=now-self.stamp<=5000 or self.equity<=0:raise ValueError('unfunded or stale')
        margin=self.equity*D('.05')
        notional=margin*5
        if self.used+margin>self.equity/2 or self.free<margin+notional*fee:
            raise ValueError('margin capacity')
        return margin,notional


def schedule(r):
    rates={k:number(r[k]) for k in RATES}
    if not all(0<=v<1 for v in rates.values()):raise ValueError('unknown fee sign')
    return rates


class Reader:
    def __init__(self,key,secret):
        if not all(isinstance(x,str) and re.fullmatch('[!-~]{1,512}',x) for x in (key,secret)):
            raise ValueError('credential')
        self.key=key
        self.secret=secret.encode()

    def get(self,path,**args):
        if path not in (KEY,BAL,POS,LEV,FEES,OPEN,ALGOS) or not KILL.is_file():
            raise PermissionError('locked preflight only')
        if 'symbol' in args:market(args['symbol'])
        q=urlencode(dict(args,timestamp=ms(),recvWindow=5000))
        sig=hmac.new(self.secret,q.encode(),hashlib.sha256).hexdigest()
        conn=http.client.HTTPSConnection('api.toobit.com',timeout=6)
        try:
            conn.request('GET',path+'?'+q+'&signature='+sig,headers={'X-BB-APIKEY':self.key})
            res=conn.getresponse()
            if res.status!=200:raise ValueError('private read')
            r=json.loads(res.read(2097152))
            if isinstance(r,dict) and 'code' in r:
                if str(r['code'])!='200':raise ValueError('exchange error')
                r=r['data']
            return r
        finally:
            conn.close()

    def funds(self):
        start=ms()
        balances=self.get(BAL,category='USDT')
        positions=self.get(POS,category='USDT')
        return Balance.parse(start,balances,positions)

    def rates(self,symbol):
        return schedule(self.get(FEES,symbol=market(symbol)))

    def check(self,symbol):
        access=self.get(KEY)['permissions']['contract']['accessMode']
        if access not in ('READ_ONLY','READ_WRITE'):raise ValueError('access')
        print('Authenticated. Futures permission',access)
        print('IP allowlist, no transfer and no withdrawal require independent verification.')
        bal=self.funds()
        print('USDT futures wallet', 'positive equity' if bal.equity>0 else 'unfunded')
        rates=self.rates(symbol)
        print('Fee rates for',symbol,*(k+'='+str(v) for k,v in rates.items()))
        if bal.equity>0:
            margin,notional=bal.budget(ms(),rates['openTakerFee']+rates['closeTakerFee'])
            print('Local preview only. Margin',margin,'USDT. Notional cap',notional,'USDT.')
        lev=self.get(LEV,symbol=symbol)
        ok=any(x['symbolId']==symbol and number(x['leverage'])==5 and x['marginType']=='ISOLATED' for x in lev)
        print('5x isolated for this symbol',ok)
        checks=[self.get(OPEN,category='USDT',limit=1)]
        for kind in ('STOP','STOP_PROFIT_LOSS'):
            checks.append(self.get(ALGOS,category='USDT',stopCategory=kind,limit=1))
        print('Flat with no detected outstanding orders',bal.used==0 and all(x==[] for x in checks))

if __name__=='__main__':
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    try:
        if not KILL.is_file() or os.getuid()!=0:raise PermissionError()
        key,secret,sym=json.loads(sys.stdin.buffer.readline(4096))
        Reader(key,secret).check(market(sym))
    except Exception:
        sys.exit('Check incomplete. Execution locked. Private response withheld.')
    print('GET-only checks complete. No credentials stored. Trading remains locked.')
