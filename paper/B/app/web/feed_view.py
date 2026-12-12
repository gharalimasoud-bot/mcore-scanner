"""Read recent acknowledged prices from the shared paper market journal."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3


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
