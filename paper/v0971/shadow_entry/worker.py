"""Matched-entry shadow. Source DB read-only. Never submit orders or modify trades."""
import json, sqlite3, time, logging, math
from decimal import Decimal
from pathlib import Path
from contextlib import closing

ROOT = Path('/var/lib/mcore-shadow-entry')
SOURCES = dict(paper='/opt/mcore-v0980-native/data/mcore-v0980-native.db',
               demo='/opt/mcore-sim984/data/simulation.db')
M15 = 900000
PROTECTED = {'native_half_r_live_ob','native_pre_tp1_125r_lock_050r'}

def classify(direction, high, low, close, confirmed, opened):
    if (direction not in ('LONG','SHORT') or confirmed is None or not 0 < confirmed <= opened
            or not all(x and math.isfinite(x) and x>0 for x in (high, low, close)) or high<=low):
        return 'unknown', None, None
    h,l,c=map(lambda x: Decimal(str(x)),(high,low,close))
    depth=((h-c) if direction=='LONG' else (c-l))/(h-l)
    elapsed=opened-confirmed
    reject=depth < Decimal('0.15') and elapsed < 180000
    return 'skip' if reject else 'keep', float(depth), elapsed

def metrics(rows):
    w=sum(x[0]=='W' for x in rows)
    l=sum(x[0]=='L' for x in rows)
    return dict(entries=len(rows),wins=w,losses=l,protected=sum(x[0]=='P' for x in rows),
                open=sum(x[2] for x in rows),win_pct=round(w*100/(w+l),2) if w+l else None,
                net=round(sum(x[1] for x in rows),6))

def compare(rows):
    known=[x for x in rows if x[3]!='unknown']
    kept=[x for x in known if x[3]=='keep']
    skipped=[x for x in known if x[3]=='skip']
    return dict(unknown=len(rows)-len(known),baseline=metrics(known),shadow=metrics(kept),
                skipped=metrics(skipped),delta=round(-sum(x[1] for x in skipped),6),
                closed_delta=round(-sum(x[1] for x in skipped if not x[2]),6))

def collect(source, state, start):
    groups={'history':[], 'forward':[]}
    with closing(sqlite3.connect('file:'+source+'?mode=ro',uri=True,timeout=.5)) as db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN')
        rows=db.execute("""SELECT t.trade_id,t.symbol,t.direction,t.opened_at_ms,t.status,
          t.target_index,t.realized_pnl,t.entry_price,t.remaining_quantity,
          o.ob_high,o.ob_low,o.retest_confirmed_at_ms,m.bid,m.ask,
          (SELECT close FROM candles WHERE symbol=t.symbol AND interval='15m'
            AND timestamp=(t.opened_at_ms/900000-1)*900000) AS last_close
          FROM v093_trades t LEFT JOIN ob_setups o ON t.ob_id=o.ob_id
          LEFT JOIN market_tickers m ON t.symbol=m.symbol""").fetchall()
        for x in rows:
            key=x['trade_id']
            opened=x['opened_at_ms']
            prior=state.execute('SELECT decision FROM decisions WHERE id=?',(key,)).fetchone()
            if not prior or prior[0]=='unknown':
                decision,depth,elapsed=classify(x['direction'],x['ob_high'],x['ob_low'],x['last_close'],
                                                x['retest_confirmed_at_ms'],opened)
                state.execute('INSERT OR REPLACE INTO decisions VALUES(?,?,?,?,?,?,?,?,?,?)',
                              (key,x['symbol'],opened,opened//M15*M15,x['ob_high'],x['ob_low'],
                               x['last_close'],depth,elapsed,decision))
            else:
                decision=prior[0]
            active=x['status']=='ACTIVE'
            net=x['realized_pnl']
            if active:
                sign=1 if x['direction']=='LONG' else -1
                mark=x['bid'] if sign==1 else x['ask']
                if not mark or mark<=0: raise ValueError('Missing executable mark')
                net+=x['remaining_quantity']*(sign*(mark-x['entry_price'])-.0008*mark)
            if x['target_index']: result='W'
            elif active: result='A'
            else:
                event=db.execute('SELECT details_json FROM v093_trade_events WHERE trade_id=? ORDER BY id DESC LIMIT 1',(key,)).fetchone()
                if not event: raise ValueError('Missing terminal event')
                result='P' if json.loads(event[0]).get('reason') in PROTECTED else 'L'
            groups['forward' if opened>=start else 'history'].append((result,net,active,decision))
    return {k:compare(v) for k,v in groups.items()}

def tick(mode,source,root=ROOT):
    now=time.time_ns()//1000000
    with closing(sqlite3.connect(root/(mode+'.db'))) as state, state:
        state.execute('CREATE TABLE IF NOT EXISTS epoch(start INTEGER)')
        state.execute('CREATE TABLE IF NOT EXISTS decisions(id TEXT PRIMARY KEY,symbol,opened,bar_end,high,low,price,depth,elapsed_ms,decision)')
        state.execute('INSERT INTO epoch SELECT ? WHERE NOT EXISTS(SELECT 1 FROM epoch)',(now,))
        start=state.execute('SELECT start FROM epoch').fetchone()[0]
        report=dict(start=start,asof=now,**collect(source,state,start))
    tmp=root/(mode+'.tmp')
    tmp.write_text(json.dumps(report,indent=2))
    tmp.replace(root/(mode+'.json'))
    return report

if __name__=='__main__':
    while True:
        for mode,source in SOURCES.items():
            try: tick(mode,source)
            except Exception: logging.exception('Shadow update failed for %s',mode)
        time.sleep(30)
