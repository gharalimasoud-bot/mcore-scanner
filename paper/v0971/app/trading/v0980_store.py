"""Single SQLite writer. No per-tick market-data persistence."""
from contextlib import contextmanager
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3

from app.strategy.v0980 import Setup, Plan, Position
from app.strategy.ob_hybrid import OrderBlock
from app.market.candles import Candle

def dump(obj):
    return json.dumps(obj,separators=(",",":"),allow_nan=False)

def setup_payload(setup):
    value=asdict(setup)
    value["consumed"]=sorted(setup.consumed)
    return value

def restore_setup(value):
    value=dict(value)
    value["ob"]=OrderBlock(**value["ob"])
    value["consumed"]=set(value["consumed"])
    return Setup(**value)

def restore_position(value):
    value=dict(value)
    plan=dict(value.pop("plan"))
    plan["targets"]=tuple(plan["targets"])
    p=Position(Plan(**plan),value.pop("opened_at"))
    for name in ("remaining","realized","stop","target_index","status","last_event"):
        setattr(p,name,value[name])
    return p

class Store:
    def __init__(self,path):
        self.path=Path(path)
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(self.path,timeout=10)
        self.db.row_factory=sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS candles (
          symbol TEXT NOT NULL, tf TEXT NOT NULL, ts INTEGER NOT NULL,
          payload TEXT NOT NULL, PRIMARY KEY(symbol,tf,ts));
        CREATE TABLE IF NOT EXISTS setups (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS trades (
          id TEXT PRIMARY KEY, model TEXT NOT NULL, symbol TEXT NOT NULL,
          payload TEXT NOT NULL, closed_at INTEGER, mark REAL);
        CREATE TABLE IF NOT EXISTS events (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, trade_id TEXT NOT NULL,
          ts INTEGER NOT NULL, kind TEXT NOT NULL, price REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS cursor (symbol TEXT PRIMARY KEY, bos_close INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS snapshots (
          model TEXT NOT NULL, ts INTEGER NOT NULL, equity REAL NOT NULL,
          PRIMARY KEY(model,ts));
        """)
        self.db.commit()

    @contextmanager
    def transaction(self):
        with self.db:
            yield

    def candles(self,symbol,tf):
        rows=self.db.execute("SELECT payload FROM candles WHERE symbol=? AND tf=? ORDER BY ts",(symbol,tf))
        return [Candle(**json.loads(r[0])) for r in rows]

    def save_candles(self,symbol,tf,rows,keep=240):
        with self.transaction():
            self.db.executemany("INSERT INTO candles VALUES(?,?,?,?) ON CONFLICT(symbol,tf,ts) DO UPDATE SET payload=excluded.payload WHERE candles.payload<>excluded.payload",
                [(symbol,tf,c.timestamp,dump(asdict(c))) for c in rows])
            self.db.execute("""DELETE FROM candles WHERE symbol=? AND tf=? AND ts NOT IN
                (SELECT ts FROM candles WHERE symbol=? AND tf=? ORDER BY ts DESC LIMIT ?)""",
                (symbol,tf,symbol,tf,keep))

    def save_setup(self,s):
        self.db.execute("INSERT OR REPLACE INTO setups VALUES(?,?)",(s.ob.ob_id,dump(setup_payload(s))))

    def setups(self):
        return [restore_setup(json.loads(r[0])) for r in self.db.execute("SELECT payload FROM setups")]

    def save_cursor(self,symbol,stamp):
        self.db.execute("INSERT OR REPLACE INTO cursor VALUES(?,?)",(symbol,stamp))

    def cursors(self):
        return dict(self.db.execute("SELECT symbol,bos_close FROM cursor"))

    def save_trade(self,trade_id,model,symbol,p,closed_at,mark):
        self.db.execute("INSERT OR REPLACE INTO trades VALUES(?,?,?,?,?,?)",
            (trade_id,model,symbol,dump(asdict(p)),closed_at,mark))

    def save_events(self,trade_id,stamp,events):
        self.db.executemany("INSERT INTO events(trade_id,ts,kind,price) VALUES(?,?,?,?)",
            [(trade_id,stamp,kind,price) for kind,price in events])

    def trades(self):
        return [(r["id"],r["model"],r["symbol"],restore_position(json.loads(r["payload"])),
                 r["closed_at"],r["mark"]) for r in self.db.execute("SELECT * FROM trades ORDER BY rowid")]

    def save_marks(self,marks):
        with self.transaction():
            self.db.executemany("UPDATE trades SET mark=? WHERE id=? AND closed_at IS NULL",
                [(price,trade_id) for trade_id,price in marks.items()])

    def snapshot(self,model,stamp,equity):
        self.db.execute("INSERT OR IGNORE INTO snapshots VALUES(?,?,?)",(model,stamp,equity))

    def snapshots(self,model):
        return [dict(r) for r in self.db.execute(
            "SELECT ts,equity FROM snapshots WHERE model=? ORDER BY ts",(model,))]
