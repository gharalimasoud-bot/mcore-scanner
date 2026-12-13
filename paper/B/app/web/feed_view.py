"""Read recent acknowledged prices from the shared paper market journal."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

from app.core import database
from app.trading.paper_profile import PROFILE


def main_market_prices(symbols):
    if not symbols or PROFILE != "main":
        return {}
    path = Path(database.DB_PATH)
    if not path.is_file():
        return {}
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='main_market_prices'").fetchone():
            return {}
        marks = db.execute(
            """SELECT symbol, price, venue_ms, sequence, updated_ns
               FROM main_market_prices WHERE symbol IN ({})""".format(
                ",".join("?" for _ in symbols)
            ), tuple(symbols),
        )
        return {symbol: {"price": price, "venue_ms": venue_ms, "sequence": sequence,
                         "updated_ns": str(updated_ns)}
                for symbol, price, venue_ms, sequence, updated_ns in marks}


def recent_tick(symbol: str, as_of_ms: int):
    journal = os.environ.get("MCORE_PAPER_JOURNAL")
    if not journal:
        return None
    try:
        uri = Path(journal).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
            row = db.execute("""SELECT payload
                FROM observations
                WHERE acknowledged=1 AND json_extract(payload,'$.kind')='tick'
                  AND json_extract(payload,'$.symbol')=?
                  AND json_extract(payload,'$.timestamp') BETWEEN ? AND ?
                  AND sequence > (SELECT MAX(sequence) - 8000 FROM observations)
                ORDER BY sequence DESC LIMIT 1""", (symbol, as_of_ms - 30_000, as_of_ms)).fetchone()
        return json.loads(row[0]) if row else None
    except sqlite3.Error:
        return None


def recent_mark(symbol: str, as_of_ms: int):
    tick = recent_tick(symbol, as_of_ms)
    return tick["price"] if tick else None
