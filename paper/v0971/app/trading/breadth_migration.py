"""Offline v0.980 paper ledger migration. Stop the worker before applying.
python -m app.trading.breadth_migration DB [--apply]
"""
import argparse
import sqlite3
import time
from pathlib import Path
from contextlib import closing
from app.trading.breadth import snapshot
from app.trading.half_r_replay import rebuild_from

KEY = 'breadth_v0981_migrated_ms'

def migrate(db, now):
    if db.execute("SELECT 1 FROM trading_meta WHERE key=?", (KEY,)).fetchone():
        return 0
    if not db.execute("SELECT 1 FROM trading_meta WHERE key='strategy_revision' AND value='v0.980'").fetchone():
        raise ValueError("Expected native v0.980 ledger")
    db.execute("CREATE INDEX IF NOT EXISTS idx_breadth_time ON candles(timestamp,symbol,open,close) WHERE interval='15m'")
    reject = []
    for t in db.execute("SELECT * FROM v093_trades ORDER BY opened_at_ms"):
        b = snapshot(db,t['opened_at_ms'])
        if not b['ready'] or t['direction'] not in ('LONG','SHORT'):
            raise ValueError('Insufficient coverage: '+t['trade_id'])
        if t['direction'] in b['blocked']:
            reject.append(t)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in reject:
        for table in ('dynamic_plans','half_r_replay_v1','v093_trade_events'):
            if table in tables:
                db.execute('DELETE FROM '+table+' WHERE trade_id=?',(t['trade_id'],))
        db.execute("DELETE FROM v093_setup_events WHERE ob_id=?",(t['ob_id'],))
        db.execute("DELETE FROM ob_setups WHERE ob_id=?",(t['ob_id'],))
        db.execute("DELETE FROM v093_trades WHERE trade_id=?",(t['trade_id'],))
    if reject:
        rebuild_from(db,now,reject[0]['opened_at_ms'])
        db.execute('DROP TABLE IF EXISTS half_r_original_snapshots')
    if db.execute("PRAGMA foreign_key_check").fetchone() or db.execute("PRAGMA integrity_check").fetchone()[0]!='ok':
        raise ValueError("Database integrity failed")
    db.execute('INSERT INTO trading_meta VALUES(?,?)',(KEY,str(now)))
    return len(reject)

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('db',type=Path)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    path=args.db.resolve(strict=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory=sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA secure_delete=ON')
        db.execute('BEGIN IMMEDIATE')
        if args.apply:
            backup=path.with_name(path.name+'.pre981.'+str(time.time_ns()))
            backup.touch(mode=0o600,exist_ok=False)
            with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as dest:
                source.backup(dest)
                if dest.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
                    raise ValueError('Backup integrity failed')
            print('Backup',backup)
        print('Rejected',migrate(db,time.time_ns()//1000000))
        print('Closed, wins, net',tuple(db.execute("SELECT count(*),sum(realized_pnl>0),sum(realized_pnl) FROM v093_trades WHERE status!='ACTIVE'").fetchone()))
        if not args.apply:
            db.rollback()
            print('Preview only')
