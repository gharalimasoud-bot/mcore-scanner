"""Publish closed public candles only. No account data or writes to the source."""
import json,sqlite3,time
from pathlib import Path
from contextlib import closing

def publish(db,folder,stamp):
    out={}
    for interval,period in [('15m',900000),('1h',3600000),('4h',14400000),('1d',86400000)]:
        last=stamp//period*period-period
        rows=db.execute("""SELECT symbol,timestamp,open,high,low,close,volume,quote_volume,trades
           FROM candles WHERE symbol IN (SELECT symbol FROM market_tickers) AND interval=? AND timestamp BETWEEN ? AND ? ORDER BY timestamp""",
           (interval,last-3*period,last))
        for symbol,t,o,h,l,c,v,q,n in rows:
            out.setdefault(interval,{}).setdefault(symbol,[]).append([t,o,h,l,c,v,t+period-1,q,n])
    tmp=folder/'bars.tmp'
    tmp.write_text(json.dumps(out,allow_nan=False,separators=(',',':')))
    tmp.chmod(0o644)
    tmp.replace(folder/'bars.json')

if __name__=='__main__':
    while True:
        stamp=time.time_ns()//1000000
        with closing(sqlite3.connect('file:/opt/mcore-v0980-native/data/mcore-v0980-native.db?mode=ro',uri=True)) as db:
            db.execute('pragma query_only=ON')
            publish(db,Path('/run/mcore-public984'),stamp)
        time.sleep(2 if stamp%900000<120000 else min(60,1+(900000-stamp%900000)/1000))
