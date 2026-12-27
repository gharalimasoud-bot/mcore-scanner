"""Toobit Futures account access. No trading path in this HTTP allowlist."""
import hashlib
import hmac
import http.client
import json
import re
from urllib.parse import urlencode

import websockets

from account import (Reader, Balance, KEY, BAL, POS, LEV, FEES, OPEN, ALGOS, KILL,
                     market, ms, number)

LISTEN='/api/v1/listenKey'
ORDER='/api/v2/futures/order'
PLAN='/api/v2/futures/algo-order'
TRADES='/api/v2/futures/user-trades'
GETS=frozenset((KEY,BAL,POS,LEV,FEES,OPEN,ALGOS,ORDER,PLAN,TRADES))
EVENTS=frozenset(('contractExecutionReport','ticketInfo','outboundContractAccountInfo',
                  'outboundContractPositionInfo','planExecutionReport'))


class Stream(websockets.connect):
    def process_redirect(self,exc):
        return exc  # Never follow a redirect with a session token.


def listen_token(value):
    if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9._~-]{12,512}',value):
        raise ValueError('bad stream token')
    return value


def check_lock():
    if not KILL.is_file() or KILL.is_symlink():raise PermissionError('missing lock')


class Private(Reader):
    def get(self,path,**args):
        return self._request('GET',path,args)

    def start_stream(self):
        return listen_token(self._request('POST',LISTEN,dict(category='USDT'))['listenKey'])

    def keepalive(self,token):
        self._request('PUT',LISTEN,dict(category='USDT',listenKey=listen_token(token)))

    def _request(self,verb,path,params):
        check_lock()
        if path==LISTEN:
            if verb not in ('POST','PUT') or set(params)!=(
                    {'category'} if verb=='POST' else {'category','listenKey'}):
                raise PermissionError('session operation')
        elif verb!='GET' or path not in GETS:raise PermissionError('account reads only')
        if params.get('category','USDT')!='USDT':raise PermissionError('category')
        if 'symbol' in params:market(params['symbol'])
        if set(params)&{'signature','timestamp','recvWindow'}:raise ValueError('envelope')
        q=urlencode(dict(params,timestamp=ms(),recvWindow=5000))
        if path!=LISTEN:
            q+='&signature='+hmac.new(self.secret,q.encode(),hashlib.sha256).hexdigest()
        conn=http.client.HTTPSConnection('api.toobit.com',timeout=5)
        try:
            check_lock()
            conn.request(verb,path+'?'+q,headers={'X-BB-APIKEY':self.key})
            response=conn.getresponse()
            if response.status!=200:raise ValueError('private response refused')
            raw=response.read(4194305)
            if len(raw)>4194304:raise ValueError('truncated response')
            obj=json.loads(raw)
            if isinstance(obj,dict) and 'code' in obj:
                if str(obj['code'])!='200':raise ValueError('private response refused')
                obj=obj.get('data')
            if obj is None and verb!='PUT':raise ValueError('no data')
            return obj
        finally:conn.close()

    def permissions(self):
        key=self.get(KEY)
        contract=key['permissions']['contract']['accessMode']
        spot=key['permissions']['spot']['accessMode']
        if not key.get('userId') or contract not in ('READ_ONLY','READ_WRITE'):
            raise ValueError('missing account permission')
        if spot not in ('NONE','READ_ONLY','READ_WRITE'):raise ValueError('unsupported access')
        return dict(contract=contract,spot=spot,leader=key.get('leadTradingApiKey') is not False)

    def order(self,client_id,algo=False):
        if not re.fullmatch(r'[A-Za-z0-9._-]{1,64}',client_id):raise ValueError('client id')
        row=self.get(PLAN if algo else ORDER,origClientOrderId=client_id,category='USDT')
        if row['clientOrderId']!=client_id:raise ValueError('unexpected order')
        return row

    def listed(self,path,**params):
        rows=self.get(path,category='USDT',limit=1000,**params)
        if not isinstance(rows,list) or len(rows)>=1000:raise ValueError('incomplete read')
        return rows

    def fills(self,symbol,since):
        return self.listed(TRADES,symbol=market(symbol),startTime=int(since))

    def snapshot(self):
        started=ms()
        balance=self.get(BAL,category='USDT')
        positions=self.get(POS,category='USDT')
        if not isinstance(balance,list) or not isinstance(positions,list):
            raise ValueError('account data')
        portfolio=Balance.parse(started,balance,positions)
        regular=self.listed(OPEN)
        algos=[]
        for kind in ('STOP','STOP_PROFIT_LOSS'):
            algos.extend(self.listed(ALGOS,stopCategory=kind))
        if ms()-started>5000:raise ValueError('snapshot timed out')
        return portfolio,[p for p in positions if number(p['position'])],regular,algos


def notice(raw):
    obj=json.loads(raw)
    if isinstance(obj,dict) and 'ping' in obj:return {'pong':obj['ping']}
    if isinstance(obj,dict) and 'pong' in obj:return None
    batch=obj if isinstance(obj,list) else [obj]
    for event in batch:
        if not isinstance(event,dict):raise ValueError('bad event')
        kind=event.get('e') or event.get('eventType')
        if kind not in EVENTS:raise ValueError('unknown event or session expired')
    # Updates are invalidations, never proof of a fill or a complete snapshot.
    return bool(batch)
