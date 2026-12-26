"""Chronological replay on admitted Paper trades. Strict simultaneous positions."""
import json,sys
from decimal import Decimal as D
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'live983'))
from sizing import Instrument

def replay(rows,specs,start,cap):
    positions=[]
    net=0
    wins=closed=skipped=busy=0
    for t in sorted(rows,key=lambda x:(x['opened_at_ms'],x['trade_id']))+[None]:
        now=t['opened_at_ms'] if t else float('inf')
        for item in positions[:]:
            end,pnl=item
            if end and end<=now:
                net+=pnl
                closed+=1
                wins+=pnl>0
                positions.remove(item)
        if not t:break
        if len(positions)>=cap:
            busy+=1
            continue
        qty,err=specs[t['symbol']].size(start+net,t['entry_price'])
        if err:
            skipped+=1
            continue
        positions.append((t['closed_at_ms'],qty*t['net_realized_pnl']/t['initial_quantity']))
    assert len(rows)==len(positions)+busy+skipped+closed
    return closed,wins,len(positions),busy,skipped,round(net,5)

if __name__=='__main__':
    history,active,info=[json.loads(Path(p).read_text(),parse_float=D) for p in sys.argv[1:]]
    rows=history['trades']+active['trades']
    assert len(history['trades'])==history['total'] and len(rows)==len({r['trade_id'] for r in rows})
    specs={c['symbol']:Instrument(c) for c in info['contracts'] if c['symbol'] in {r['symbol'] for r in rows}}
    for equity in (30,1000):
        for cap in (1,2,3,4,5,10):
            print(equity,cap,*replay(rows,specs,D(equity),cap))
