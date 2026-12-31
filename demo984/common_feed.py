"""One-way export of closed bars and signal state. No paper account or quotes."""
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from contextlib import closing

SOURCE=Path('/opt/mcore-v0980-native/data/mcore-v0980-native.db')
ROOT=Path('/run/mcore-input984')
DUR={'15m':900000,'1h':3600000,'4h':14400000,'1d':86400000}
WAIT='WAITING_1M_RETEST'
FIELDS=('ob_id symbol direction ob_high ob_low entry score score_json created_at_ms '
        'expires_at_ms bos_swing_price status touch_count last_touch_at_ms was_inside_ob '
        'last_5m_processed_ms five_min_confirmed_at_ms retest_confirmed_at_ms leverage '
        'direction_score direction_score_json native_confirmation_cursor_ms native_mss_at_ms '
        'native_mss_level native_entry_reason native_entry_reason_at_ms').split()


def now():return time.time_ns()//1000000


def emit(path,obj):
    tmp=path.with_suffix('.next')
    tmp.write_text(json.dumps(obj,allow_nan=False,separators=(',',':')))
    tmp.chmod(0o644)
    tmp.replace(path)


def source():
    db=sqlite3.connect(SOURCE.as_uri()+'?mode=ro',uri=True,timeout=.2)
    db.execute('pragma query_only=ON')
    return db


def signals(db,t):
    rows=db.execute('SELECT '+','.join(FIELDS)+""" FROM ob_setups
        WHERE created_at_ms>? AND status IN ('WAITING_1M_RETEST','WAITING_5M_CONFIRMATION')
        ORDER BY score+coalesce(direction_score,0) DESC,created_at_ms DESC""",(t-43200000,)).fetchall()
    result=[dict(zip(FIELDS,r)) for r in rows]
    # Keep only the setup, never copy a trade or treat Paper activation as a fill.
    recent=db.execute('SELECT '+','.join(FIELDS)+""",entry_activated_at_ms FROM ob_setups
        WHERE status='ACTIVE' AND entry_activated_at_ms>? AND entry_activated_at_ms<=?
        AND expires_at_ms>? AND retest_confirmed_at_ms IS NOT NULL
        AND native_confirmation_cursor_ms IS NOT NULL""",(t-15000,t,t))
    for row in recent:
        result.append(dict(zip(FIELDS,row),status=WAIT,grace_until=row[-1]+15000))
    # Carry the original rejection even if the local crossing was missed.
    for setup in result:
        if not (setup.get('native_entry_reason_at_ms') or 'grace_until' in setup):
            continue
        row=db.execute("""SELECT timestamp_ms,details_json FROM v093_setup_events
            WHERE ob_id=? AND event_type='ENTRY_REJECTED'
            AND json_extract(details_json,'$.reason')='OB_SHALLOW_15_FAST_3M'
            ORDER BY timestamp_ms,id LIMIT 1""",(setup['ob_id'],)).fetchone()
        if row:setup['shallow_source']=list(row)
    return result


def export_bars(db,tf,t,depth):
    step=DUR[tf]
    end=t//step*step
    return db.execute("""SELECT symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades
        FROM candles WHERE symbol IN (SELECT symbol FROM market_tickers)
        AND interval=? AND timestamp>=? AND timestamp<?""",(tf,end-depth*step,end)).fetchall()


def run():
    seen={}
    last={}
    versions={}
    while True:
        t=now()
        try:
            for tf,step in DUR.items():
                period=2 if t%step<150000 else 45
                if t-last.get(tf,0)<period*1000:continue
                with closing(source()) as db:
                    rows=export_bars(db,tf,t,4)
                digest=hashlib.sha256(repr(rows).encode()).hexdigest()
                if seen.get(tf)!=digest:
                    with closing(source()) as db:
                        data=export_bars(db,tf,t,64 if tf=='15m' else 24)
                    version=str(now())
                    emit(ROOT/(tf+'.json'),dict(version=version,rows=data))
                    versions[tf]=version
                    seen[tf]=digest
                last[tf]=t
            with closing(source()) as db:
                rows=signals(db,t)
                invalid=[x[0] for x in db.execute("SELECT ob_id FROM ob_setups WHERE status='INVALIDATED' AND created_at_ms>?",(t-86400000,))]
            payload=dict(invalid=invalid,stamp=t,versions=versions,rows=rows)
            if rows!=getattr(run,'rows',None) or t-getattr(run,'pulse',0)>=4000 or versions!=getattr(run,'versions',{}):
                emit(ROOT/'signals.json',payload)
                run.rows=rows
                run.pulse=t
                run.versions=versions.copy()
        except (sqlite3.Error,OSError,ValueError) as exc:
            print('Feed unavailable',type(exc).__name__,flush=True)
        time.sleep(1)


if __name__=='__main__':run()
