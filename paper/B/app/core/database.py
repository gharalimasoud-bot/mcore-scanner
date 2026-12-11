import sqlite3
from pathlib import Path
from contextlib import contextmanager

ROOT_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT_DIR / "data"
DB_PATH = DATA_DIR / "paper-b.sqlite3"
DATA_DIR.mkdir(exist_ok=True)


@contextmanager
def get_db():
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def init_db():
    """Create an empty v0.93 market-data database; no legacy trade tables/data."""
    with get_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS system_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS candles (
            symbol TEXT NOT NULL,
            interval TEXT NOT NULL,
            timestamp INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            quote_volume REAL NOT NULL,
            trades INTEGER NOT NULL,
            PRIMARY KEY(symbol,interval,timestamp)
        );
        CREATE INDEX IF NOT EXISTS idx_candles_lookup
            ON candles(symbol,interval,timestamp);
        """)
        defaults = {"initial_equity":"1000", "leverage":"10", "allocation_percent":"1"}
        for key, value in defaults.items():
            db.execute("INSERT OR IGNORE INTO system_state(key,value) VALUES(?,?)", (key,value))


if __name__ == "__main__":
    init_db()
    print(f"Fresh M-CORE v0.93 database initialized: {DB_PATH}")
