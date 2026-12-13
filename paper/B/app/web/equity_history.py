"""Read the account and store Overview history outside the market writer."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

from app.core import database
from app.strategy.ob_hybrid import net_pnl
from app.trading.paper_risk import FEE_RATE, INITIAL_EQUITY

HOUR_MS = 3_600_000
FILENAME = "overview-equity.sqlite3"
DEPLOYMENTS = Path(__file__).with_name("strategy-deployments.json")
FIELDS = ("timestamp_ms", "initial_equity_usd", "equity_usd", "realized_pnl_usd",
          "unrealized_pnl_usd", "change_percent")
LEGACY = "v093_equity_snapshots"
STORED = "hourly_snapshots"
SCHEMA = """
CREATE TABLE IF NOT EXISTS hourly_snapshots (
    hour_start_ms INTEGER PRIMARY KEY,
    timestamp_ms INTEGER NOT NULL UNIQUE,
    initial_equity_usd REAL NOT NULL,
    equity_usd REAL NOT NULL,
    realized_pnl_usd REAL NOT NULL,
    unrealized_pnl_usd REAL NOT NULL,
    change_percent REAL NOT NULL,
    ticker_positions INTEGER NOT NULL,
    candle_positions INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS strategy_deployments (
    strategy_revision TEXT NOT NULL,
    activated_at_ms INTEGER NOT NULL,
    previous_revision TEXT,
    source TEXT NOT NULL,
    PRIMARY KEY (strategy_revision, activated_at_ms)
);
"""


def readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return db


def table_exists(db, name):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'", (name,)).fetchone()


def read_equity(account, clock=time.time_ns):
    """Value one real SQLite read view at the time it is acquired."""
    with closing(readonly(account)) as db:
        db.execute("BEGIN")
        initial = db.execute("SELECT value FROM trading_meta WHERE key='initial_equity'").fetchone()
        now = clock() // 1_000_000
        initial = float(initial[0]) if initial else INITIAL_EQUITY
        realized = db.execute("SELECT COALESCE(SUM(realized_pnl),0) FROM v093_trades").fetchone()[0]
        trades = db.execute("""SELECT symbol,direction,entry_price,remaining_quantity
                               FROM v093_trades WHERE status='ACTIVE'""").fetchall()
        market_table = table_exists(db, "main_market_prices")
        ticker_count = candle_count = 0
        unrealized = 0.0
        for trade in trades:
            mark = None
            if market_table:
                mark = db.execute("""SELECT price FROM main_market_prices WHERE symbol=?
                                     AND venue_ms BETWEEN ? AND ?""", (trade["symbol"], now - 30_000, now)).fetchone()
            if mark:
                ticker_count += 1
            else:
                mark = db.execute("""SELECT close FROM candles WHERE symbol=? AND interval='1m'
                                     AND timestamp<=? ORDER BY timestamp DESC LIMIT 1""",
                                  (trade["symbol"], now // 60_000 * 60_000 - 60_000)).fetchone()
                if not mark:
                    raise RuntimeError(f"No recorded price for active paper symbol {trade['symbol']}")
                candle_count += 1
            unrealized += net_pnl(trade["entry_price"], mark[0], trade["direction"],
                                  trade["remaining_quantity"], FEE_RATE)
    equity = initial + realized + unrealized
    return (now // HOUR_MS * HOUR_MS, now, initial, equity, realized, unrealized,
            (equity / initial - 1) * 100 if initial > 0 else 0.0, ticker_count, candle_count)


def capture(account, store, clock=time.time_ns):
    # Duplicate firing or boot catch-up need not reopen the trading account.
    with closing(sqlite3.connect(store, timeout=2)) as db:
        db.executescript(SCHEMA)
        hour = clock() // 1_000_000 // HOUR_MS * HOUR_MS
        if db.execute("SELECT 1 FROM hourly_snapshots WHERE hour_start_ms=?", (hour,)).fetchone():
            return False
        sample = read_equity(account, clock)
        with db:
            return db.execute("INSERT OR IGNORE INTO hourly_snapshots VALUES(?,?,?,?,?,?,?,?,?)", sample).rowcount == 1


def register(store, revision, timestamp, source, previous=None):
    if not revision or not source or timestamp <= 0 or timestamp > time.time_ns() // 1_000_000:
        raise ValueError("A revision, an observed activation timestamp and its source are required")
    with closing(sqlite3.connect(store, timeout=2)) as db:
        db.executescript(SCHEMA)
        with db:
            db.execute("INSERT OR IGNORE INTO strategy_deployments VALUES(?,?,?,?)",
                       (revision, timestamp, previous, source))


def snapshots_from(db, table, hourly):
    fields = ",".join(FIELDS)
    if not hourly or table == STORED:
        return db.execute(f"SELECT {fields} FROM {table} ORDER BY timestamp_ms").fetchall()
    return db.execute(f"""SELECT {fields} FROM {LEGACY} WHERE timestamp_ms IN (
        SELECT MAX(timestamp_ms) FROM {LEGACY} GROUP BY timestamp_ms / ?
    ) ORDER BY timestamp_ms""", (HOUR_MS,)).fetchall()


def history(account, store, *, hourly):
    activations = json.loads(DEPLOYMENTS.read_text())
    with closing(readonly(account)) as db:
        rows = snapshots_from(db, LEGACY, hourly)
        if table_exists(db, "strategy_activation_history"):
            activations.extend(dict(row) for row in db.execute(
                "SELECT strategy_revision,previous_revision,activated_at_ms FROM strategy_activation_history"))
    if store.is_file():
        with closing(readonly(store)) as db:
            if table_exists(db, STORED):
                rows += snapshots_from(db, STORED, hourly)
            if table_exists(db, "strategy_deployments"):
                activations.extend(dict(row) for row in db.execute("SELECT * FROM strategy_deployments"))
    points = {}
    for row in sorted(rows, key=lambda row: row["timestamp_ms"]):
        point = dict(row)
        timestamp = point["timestamp_ms"]
        point["hour_start_ms"] = timestamp // HOUR_MS * HOUR_MS
        points[point["hour_start_ms"] if hourly else timestamp] = point
    markers = {(row["activated_at_ms"], row["strategy_revision"]): row for row in activations}
    return {"snapshots": list(points.values()), "activations": [markers[key] for key in sorted(markers)]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", type=Path, default=database.DB_PATH)
    parser.add_argument("--store", type=Path)
    parser.add_argument("--revision")
    parser.add_argument("--activated-at-ms", type=int)
    parser.add_argument("--source")
    parser.add_argument("--previous")
    args = parser.parse_args()
    store = args.store or args.account.with_name(FILENAME)
    if args.revision:
        if args.activated_at_ms is None:
            parser.error("--activated-at-ms is required with --revision")
        register(store, args.revision, args.activated_at_ms, args.source, args.previous)
    else:
        print("Recorded an hourly equity snapshot" if capture(args.account, store)
              else "This UTC hour already has an equity snapshot")


if __name__ == "__main__":
    main()
