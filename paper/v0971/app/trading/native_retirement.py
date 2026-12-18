"""Append-only OB identities. Keep the companion file across main DB restores."""
import sqlite3
from contextlib import closing
from app.core import database

SCHEMA = "CREATE TABLE IF NOT EXISTS native_retired_ob(ob_id TEXT PRIMARY KEY NOT NULL)"
INSERT = "INSERT OR IGNORE INTO native_retired_ob(ob_id) VALUES(?)"


def retire(db, ids):
    """Write ahead of the trading transaction. A crash forfeits the opportunity."""
    rows = [(key,) for key in ids]
    if not rows:
        return False
    path = database.DB_PATH.with_suffix(".retired.sqlite3")
    with closing(sqlite3.connect(path, timeout=30)) as journal, journal:
        journal.execute(SCHEMA)
        added = journal.executemany(INSERT, rows).rowcount
    db.execute(SCHEMA)
    mirrored = db.executemany(INSERT, rows).rowcount
    return added == mirrored == len(rows)


def reconcile(db, pending):
    db.execute(SCHEMA)
    db.execute("""INSERT OR IGNORE INTO native_retired_ob
        SELECT ob_id FROM v093_trades
        UNION SELECT ob_id FROM ob_setups WHERE status<>? OR trade_id IS NOT NULL
            OR entry_activated_at_ms IS NOT NULL OR native_entry_reason IS NOT NULL
        UNION SELECT ob_id FROM v093_setup_events WHERE event_type IN
            ('ENTRY_REJECTED','TRADE_ACTIVATED','OB_INVALIDATED','EXPIRED')""", (pending,))
    path = database.DB_PATH.with_suffix(".retired.sqlite3")
    with closing(sqlite3.connect(path, timeout=30)) as journal, journal:
        journal.execute(SCHEMA)
        journal.executemany(INSERT, db.execute("SELECT ob_id FROM native_retired_ob"))
        db.executemany(INSERT, journal.execute("SELECT ob_id FROM native_retired_ob"))
    db.execute("""UPDATE ob_setups SET status='EXPIRED',
        native_entry_reason=coalesce(native_entry_reason,'OB_ALREADY_RETIRED')
        WHERE status=? AND ob_id IN (SELECT ob_id FROM native_retired_ob)""",(pending,))
