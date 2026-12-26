"""Interactive provisioning only. Shadow has no access to the resulting credential."""
import hashlib,hmac,http.client,json,os,re,resource,subprocess,sys,time
from pathlib import Path
from decimal import Decimal as D

LOCK=Path('/etc/mcore-live983/KILL')
OUT=Path('/etc/credstore.encrypted/mcore-live983.cred')

def verify(pair,save):
    if not LOCK.is_file() or os.getuid()!=0:raise ValueError()
    if not isinstance(pair,list) or len(pair)!=2 or not all(
        isinstance(x,str) and re.fullmatch(r'[!-~]{1,512}',x) for x in pair):raise ValueError()
    key,secret=pair
    def get(path,prefix=''):
        if not LOCK.is_file():raise PermissionError()
        q=prefix+'timestamp='+str(time.time_ns()//1000000)+'&recvWindow=5000'
        sig=hmac.new(secret.encode(),q.encode(),hashlib.sha256).hexdigest()
        c=http.client.HTTPSConnection('api.toobit.com',timeout=10)
        try:
            c.request('GET',path+'?'+q+'&signature='+sig,headers={'X-BB-APIKEY':key})
            r=c.getresponse()
            if r.status!=200:raise ValueError()
            data=json.loads(r.read(1048576))
            if isinstance(data,list):return data
            if str(data.get('code'))!='200':raise ValueError()
            return data['data']
        finally:c.close()
    info=get('/api/v2/user/query-api')
    access=info['permissions']['contract']['accessMode']
    if access not in ('READ_WRITE','READ_ONLY'):raise PermissionError()
    print('Contract access',access)
    print('IP whitelist, transfers and withdrawals require independent verification. Execution locked.')
    assets=get('/api/v1/futures/balance')
    if not any(x['coin']=='USDT' for x in assets):raise ValueError()
    print('USDT futures account visible. No allocation change.')
    if save:
        if OUT.exists():raise FileExistsError()
        data=json.dumps(pair).encode()
        enc=subprocess.run(['systemd-creds','encrypt','--with-key=host','--name=mcore-live983','-','-'],
                          input=data,capture_output=True,check=True).stdout
        check=subprocess.run(['systemd-creds','decrypt','--name=mcore-live983','-','-'],
                            input=enc,capture_output=True,check=True).stdout
        if data!=check or not LOCK.is_file():raise ValueError()
        with OUT.open('xb') as f:f.write(enc)
        print('Encrypted credential saved. No service loads it.')
    # An observed rate for a specific historical fill is not a current fee schedule.
    fills=get('/api/v2/futures/user-trades','symbol=BTC-SWAP-USDT&limit=100&')
    if not fills:
        print('No BTC fill evidence. Fee rates unknown.')
        return
    c=http.client.HTTPSConnection('api.toobit.com',timeout=10)
    c.request('GET','/api/v1/exchangeInfo')
    specs=json.load(c.getresponse())['contracts']
    mult=D(next(x['contractMultiplier'] for x in specs if x['symbol']=='BTC-SWAP-USDT'))
    for role in (True,False):
        rates={(D(f['commission'])-D(f.get('makerRebate','0')))/(mult*D(f['qty'])*D(f['price']))
             for f in fills if f['symbol']=='BTC-SWAP-USDT' and f['isMaker'] is role and f['commissionAsset']=='USDT'}
        print('Historical BTC maker' if role else 'Historical BTC taker',
              'rate range '+str((min(rates),max(rates))) if rates else 'unknown')

if __name__=='__main__':
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    try:
        pair,save=json.loads(sys.stdin.buffer.readline(4096))
        verify(pair,save is True)
    except Exception:
        sys.exit('Verification stopped. No activation. Private details withheld.')
