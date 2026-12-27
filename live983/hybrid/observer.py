"""Credential-free status publisher. OS denies network and writes to both engines."""
from pathlib import Path
import hashlib
import json
import os
import sqlite3
import time
from account import KILL, ms
from comparison import analyze
from live_data import links,publish_watch,bind_market,Projections
from bridge import decision
from router import LockedBroker, native, MAX_POSITIONS

ROOT=Path(__file__).resolve().parent
DEMO=Path('/opt/mcore-sim984')
PUBLIC=Path('/var/lib/mcore-shadow983/public/status.json')


def compare(source=DEMO):
    manifest=json.loads((ROOT/'strategy.json').read_text())
    required={'app/demo.py','app/trading/native_execution.py','app/trading/smart_targets.py',
              'app/trading/paper_risk.py','app/trading/dynamic.py','app/trading/v093_service.py'}
    if not required<=manifest.keys():raise ValueError('incomplete strategy manifest')
    mismatch=[name for name,expected in manifest.items() if any(
        not (folder/name).is_file() or hashlib.sha256((folder/name).read_bytes()).hexdigest()!=expected
        for folder in (ROOT,source))]
    return len(manifest),mismatch


def snapshot(db,files,metadata):
    count,diff=files
    stats=db.execute("""SELECT count(*),coalesce(sum(r.route='maker' AND e.reason='filled'),0),
      coalesce(sum(r.route='taker' AND e.reason='filled'),0)
      FROM demo_routes r JOIN demo_evidence e USING(ob_id,ts)""").fetchone()
    recent=db.execute("""SELECT a.ts,a.symbol,r.route||' · '||e.reason
      FROM demo_routes r JOIN demo_evidence e USING(ob_id,ts) JOIN demo_attempts a USING(ob_id,ts)
      ORDER BY a.ts DESC LIMIT 8""").fetchall()
    return dict(stamp=ms(),version='locked-hybrid',kill=KILL.is_file(),execution=False,
                modules=count,parity=not diff,attempts=stats[0],maker=stats[1],taker=stats[2],
                positions=db.execute("SELECT count(*) FROM v093_trades WHERE status='ACTIVE'").fetchone()[0],
                targets=db.execute("SELECT count(*) FROM demo_exit_orders").fetchone()[0],
                pending=db.execute("SELECT count(*) FROM demo_orders WHERE state='pending'").fetchone()[0],
                recent=[list(row) for row in recent],routing=analyze(db,metadata['ticks']),
                reference_ms=metadata['stamp'])


def main():
    if MAX_POSITIONS!=10 or native.LEVERAGE!=5 or not native.ledger.NATIVE:
        raise RuntimeError('strategy configuration')
    try:LockedBroker().send()
    except PermissionError:pass
    else:raise RuntimeError('lock self-test failed')
    db=sqlite3.connect('file:'+str(DEMO/'data/simulation.db')+'?mode=ro',uri=True,timeout=.25)
    db.execute('PRAGMA query_only=ON')
    db.row_factory=sqlite3.Row
    bind_market(DEMO/'data/simulation.db')
    projections=Projections()
    metadata=json.loads((ROOT/'ticks.json').read_text())
    refresh=0
    while True:
        if ms()>=refresh:
            files=compare()
            refresh=ms()+60000
            if files[1]:print('Parity mismatch',files[1],flush=True)
        try:
            if not KILL.is_file():raise RuntimeError('missing lock marker')
            db.execute('BEGIN')
            try:
                report=snapshot(db,files,metadata)
                publish_watch(db,not files[1])
            finally:db.rollback()
            report.update(links(),qualified=projections.accepted,declined=projections.rejected,
                          last_filter=projections.last_reason)
            tmp=PUBLIC.with_suffix('.next')
            tmp.write_text(json.dumps(report,allow_nan=False))
            tmp.chmod(0o644)
            os.replace(tmp,PUBLIC)
        except sqlite3.OperationalError:
            print('Source busy. Status will age out.',flush=True)
        end=time.monotonic()+5
        while time.monotonic()<end:
            time.sleep(.2)
            try:projections.poll(db,not files[1])
            except (ValueError,KeyError,TypeError,OSError,sqlite3.Error):pass

if __name__=='__main__':main()
