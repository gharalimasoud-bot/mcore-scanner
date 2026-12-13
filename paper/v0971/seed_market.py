"""Populate a pristine v0.971 database with closed market candles only."""
import sqlite3
import sys
import time
from pathlib import Path

from app.core.database import get_db, init_db
from app.market.candles import INTERVAL_MS

COLUMNS = "symbol,interval,timestamp,open,high,low,close,volume,quote_volume,trades"


def seed(source: Path):
    now = time.time_ns() // 1_000_000
    init_db()
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as old, get_db() as new:
        for interval, duration in INTERVAL_MS.items():
            closed_open = (now // duration - 1) * duration
            rows = old.execute(
                f"SELECT {COLUMNS} FROM candles WHERE interval=? AND timestamp BETWEEN ? AND ?",
                (interval, closed_open - duration * 999, closed_open),
            )
            new.executemany(f"INSERT OR IGNORE INTO candles ({COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        print(f"Seeded {new.total_changes} closed market candles")


if __name__ == "__main__":
    seed(Path(sys.argv[1]))
