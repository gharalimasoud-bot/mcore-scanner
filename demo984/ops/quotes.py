"""Install a reversible SQLite write filter without restarting a price feed."""
import sqlite3
import sys
from pathlib import Path
from contextlib import closing

NAME='mcore984_idle_book'
PATH=Path('/opt/mcore-sim984/data/simulation.db')
SQL=f"""
CREATE TRIGGER {NAME}
BEFORE UPDATE OF bid,ask ON market_tickers
WHEN NEW.bid IS OLD.bid AND NEW.ask IS OLD.ask
 AND NEW.updated_at_ms>=OLD.updated_at_ms
 AND NEW.updated_at_ms<OLD.updated_at_ms+500
 AND NEW.event_time_ms IS OLD.event_time_ms
 AND NEW.price_received_at_ms IS OLD.price_received_at_ms
 AND NEW.last_price IS OLD.last_price
 AND OLD.symbol<>'BTC-SWAP-USDT'
 AND NOT EXISTS (SELECT 1 FROM v093_trades WHERE status='ACTIVE' AND symbol=OLD.symbol)
 AND NOT EXISTS (SELECT 1 FROM ob_setups WHERE status IN ('WAITING_1M_RETEST','WAITING_5M_CONFIRMATION') AND symbol=OLD.symbol)
BEGIN
 SELECT RAISE(IGNORE);
END
"""

def apply(db,enable):
    db.execute('BEGIN IMMEDIATE')
    try:
        # Refuse a Paper DB or a deployment without indexes for the hot lookups.
        names={r[0] for r in db.execute('select name from sqlite_master')}
        if not {'demo_attempts','demo_funding','idx_ob_setups_status_symbol','idx_v093_trades_status_symbol'}<=names:
            raise ValueError('not the expected Demo database')
        db.execute('drop trigger if exists '+NAME)
        if enable:db.execute(SQL)
        db.commit()
    except Exception:
        db.rollback()
        raise

if __name__=='__main__':
    if sys.argv[1:] not in (['install'],['rollback']):raise SystemExit('install or rollback')
    with closing(sqlite3.connect(PATH.as_uri()+'?mode=rw',uri=True,timeout=.1)) as db:
        apply(db,sys.argv[1]=='install')
