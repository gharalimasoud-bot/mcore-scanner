"""Public metadata only. Evaluate feasibility at reference sizes, never account data."""
from decimal import Decimal as D
import collections,json,time,urllib.request
from app.exchange.toobit import is_crypto_usdt_contract
from app.trading.demo_sizing import Instrument
from router import targets
def fetch(path):
    with urllib.request.urlopen('https://api.toobit.com'+path,timeout=10) as r:
        return json.load(r)
def run():
    t=time.time()*1000
    diff=fetch('/api/v1/time')['serverTime']
    print('clock offset ms',round(int(diff)-(time.time()*1000+t)/2))
    symbols={x['symbol']:x for x in fetch('/api/v1/exchangeInfo')['contracts'] if is_crypto_usdt_contract(x)}
    prices={x['s']:D(x['p']) for x in fetch('/quote/v1/contract/ticker/price')}
    print('universe',len(symbols))
    for capital in (15,30,50,100,250,1000):
        c=collections.Counter()
        for symbol,row in symbols.items():
            try:
                s=Instrument(row)
                p=prices[symbol]
                q,reason=s.size(D(capital),p)
                if reason:
                    c[reason]+=1
                    continue
                c['entry']+=1
                for frac in [50,75]:
                    units=q
                    for i in range(3):
                        cut=units*D(frac)/100//s.step*s.step
                        if cut<=0 or s.validate(cut,p) or s.validate(units-cut,p):break
                        units-=cut
                        if not i:c['first'+str(frac)]+=1
                    else:c['three'+str(frac)]+=1
            except (ArithmeticError,KeyError,ValueError):
                c['unknown']+=1
        print(capital,dict(c))
if __name__=='__main__':run()

def snapshot(dest):
    """Public reference for offline route comparisons only, never order sizing."""
    items=fetch('/api/v1/exchangeInfo')['contracts']
    ticks={c['symbol']:str(Instrument(c).tick) for c in items if is_crypto_usdt_contract(c)}
    if not ticks:raise ValueError('missing metadata')
    dest.write_text(json.dumps(dict(stamp=time.time_ns()//1000000,ticks=ticks)))
