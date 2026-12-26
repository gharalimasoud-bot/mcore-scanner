"""Move very old public intraday candles to checksum-verified local archives.
Never alter positions, setups, events, funding, equity or order history.
"""
from contextlib import closing
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
import zlib
from maintain import DATA,BASE,GIB,sync

LIMITS={'15m':180,'1h':365,'4h':730}
BATCH=128


def archive_batch(db,folder,symbol,tf,cutoff):
    # Bound each locked write. Retain at least 2500 bars even on sparse markets.
    row=db.execute('''select timestamp from candles where symbol=? and interval=?
                     order by timestamp desc limit 1 offset 2499''',(symbol,tf)).fetchone()
    if not row or db.execute("select 1 from v093_trades where status='ACTIVE' and symbol=?",(symbol,)).fetchone():
        return 0
    boundary=min(cutoff,row[0])
    sql='''select symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades
           from candles where symbol=? and interval=? and timestamp<? order by timestamp limit ?'''
    args=(symbol,tf,boundary,BATCH)
    rows=db.execute(sql,args).fetchall()
    if not rows:return 0
    raw=json.dumps(rows,allow_nan=False,separators=(',',':')).encode()
    digest=hashlib.sha256(raw).hexdigest()
    dest=folder/(digest+'.json.zlib')
    if not dest.exists():
        tmp=dest.with_suffix('.tmp')
        tmp.write_bytes(zlib.compress(raw,3))
        sync(tmp)
        os.replace(tmp,dest)
        sync(folder)
    if zlib.decompress(dest.read_bytes())!=raw:raise ValueError('archive mismatch')
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute(sql,args).fetchall()!=rows:raise ValueError('candles changed')
        if db.execute("select 1 from v093_trades where status='ACTIVE' and symbol=?",(symbol,)).fetchone():return 0
        count=db.execute('delete from candles where symbol=? and interval=? and timestamp<=?',
                         (symbol,tf,rows[-1][2])).rowcount
        if count!=len(rows):raise ValueError('unexpected count')
    return count


def run():
    os.umask(0o077)
    today=dt.datetime.now(dt.timezone.utc).date().isoformat()
    manifest=json.loads((BASE/today/'manifest.json').read_text())
    if not manifest.get('verified') or manifest['day']!=today:raise RuntimeError('backup required')
    if shutil.disk_usage(BASE).free<5*GIB:raise RuntimeError('insufficient archive space')
    folder=BASE/'cold'/today
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    total=0
    with closing(sqlite3.connect((DATA/'simulation.db').as_uri()+'?mode=rw',uri=True,timeout=.05)) as db:
        db.execute('select 1 from demo_funding limit 1')
        symbols=db.execute('select symbol from market_tickers').fetchall()
        for tf,days in LIMITS.items():
            cutoff=int(time.time()-86400*days)*1000
            for (symbol,) in symbols:
                if time.time()%900<100 or time.time()%900>830:return
                if not db.execute('select 1 from candles where symbol=? and interval=? and timestamp<? limit 1',
                                  (symbol,tf,cutoff)).fetchone():continue
                for _ in range(3):
                    n=archive_batch(db,folder,symbol,tf,cutoff)
                    if not n:break
                    total+=n
                    time.sleep(.08)
    print(total,'closed candles archived')


if __name__=='__main__':run()
