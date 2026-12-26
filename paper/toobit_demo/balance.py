"""One-shot private GET. No redirects, storage of credentials, raw response or order routes."""
import hashlib,hmac,http.client,json,resource,sys,time
from pathlib import Path
from decimal import Decimal

def classify(rows):
    if not isinstance(rows,list) or not rows or any(not isinstance(x,dict) or not x.get('coin') for x in rows):
        return 'Authentication or response validation failed'
    demo=[x for x in rows if x['coin']=='TBV_USDT']
    if not demo:
        return 'Authenticated. No TBV_USDT in futures balance'
    if len(rows)!=1:
        return 'Authenticated. Mixed assets. Account isolation unverified'
    amount=Decimal(demo[0]['availableBalance'])
    if not amount.is_finite() or amount<0:
        return 'Invalid balance'
    return 'Authenticated. TBV_USDT reported. Available '+str(amount)+'. Demo-only order routing unverified'

def check():
    if Path('KILL').exists():
        return 'Disabled'
    key,secret=json.loads(sys.stdin.buffer.readline(4096))
    if not all(isinstance(s,str) and s.isascii() and s.isprintable() and 0<len(s)<512 for s in (key,secret)):
        return 'Invalid input'
    q='timestamp='+str(time.time_ns()//1000000)+'&recvWindow=5000'
    sig=hmac.new(secret.encode(),q.encode(),hashlib.sha256).hexdigest()
    conn=http.client.HTTPSConnection('api.toobit.com',timeout=10)
    conn.request('GET','/api/v1/futures/balance?'+q+'&signature='+sig,headers={'X-BB-APIKEY':key})
    r=conn.getresponse()
    if r.status!=200:
        return 'Authentication not verified. HTTP '+str(r.status)
    return classify(json.loads(r.read(1048576)))
if __name__=='__main__':
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    try:
        print(check())
    except Exception:
        print('Private check failed. Details withheld')
    print('Execution locked')
