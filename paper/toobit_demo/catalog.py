"""One-shot public discovery. Never use public hits as trading permissions."""
import http.client,json,re,time,sqlite3
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

def scan(db):
    c=http.client.HTTPSConnection('api.toobit.com',timeout=10)
    def read(path):
        c.request('GET',path)
        resp=c.getresponse()
        data=resp.read()
        if resp.status!=200:
            raise RuntimeError('HTTP '+str(resp.status))
        return json.loads(data)
    contracts=read('/api/v1/exchangeInfo')['contracts']
    roots={x['symbol'].split('-')[0] for x in contracts if re.fullmatch('[A-Z0-9]+-SWAP-USDT',x['symbol'])}
    db.execute('create table if not exists quotes(symbol text primary key,bid text,ask text,stamp integer)')
    print('candidates',len(roots),'published demo specs',sum(x['symbol'].startswith('TBV_') for x in contracts),flush=True)
    for i,base in enumerate('BTC ETH SOL XRP DOGE BNB LINK LTC'.split()):
        symbol='TBV_'+base+'-SWAP-TBV_USDT'
        if Path("KILL").exists(): break
        time.sleep(.55)
        try:
            rows=read('/quote/v1/ticker/bookTicker?symbol='+quote(symbol))
        except RuntimeError as err:
            print('stopped',i,base,err)
            break
        for row in rows:
            if row['s']==symbol and 0<Decimal(row['b'])<Decimal(row['a']) and 0<=time.time()*1000-int(row['t'])<300000:
                db.execute('insert or replace into quotes values(?,?,?,?)',(symbol,row['b'],row['a'],row['t']))
                db.commit()
                print(base,flush=True)
    print('verified public books',db.execute('select count(*) from quotes').fetchone()[0])

if __name__=='__main__':
    if Path('KILL').exists():
        raise SystemExit('Disabled')
    scan(sqlite3.connect('demo.db'))
