"""Build fresh Main/Lab C data from stopped account snapshots and a live journal tail."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

ACCOUNTS = {"main": "paper-b.sqlite3", "lab-c": "mcore-v0962.db"}


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def snapshot(source, backup):
    # SQLite's backup captures committed WAL contents in a standalone file.
    with closing(readonly(source)) as live, closing(sqlite3.connect(backup)) as saved:
        live.backup(saved)
    restore = backup.with_suffix(".restore")
    with closing(readonly(backup)) as saved, closing(sqlite3.connect(restore)) as trial:
        saved.backup(trial)
        if trial.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise RuntimeError(f"Trial restore failed for {backup}")
    restore.unlink()


def reset(root, staged, backup):
    for profile, filename in ACCOUNTS.items():
        before = root / "accounts" / profile / "data"
        saved = backup / profile / "sqlite"
        saved.mkdir(mode=0o700, parents=True)
        for original in sorted(before.iterdir()):
            if original.name in (filename, "feed-progress.sqlite3", "overview-equity.sqlite3"):
                snapshot(original, saved / original.name)
        fresh = staged / profile / "data" / filename
        with closing(sqlite3.connect(fresh)) as db, db:
            db.execute("ATTACH DATABASE ? AS saved", (str(saved / filename),))
            db.execute("INSERT INTO main.candles SELECT * FROM saved.candles")
            count = db.execute("SELECT COUNT(*) FROM main.candles").fetchone()[0]
            assert count and count == db.execute("SELECT COUNT(*) FROM saved.candles").fetchone()[0]
            assert float(db.execute("SELECT value FROM trading_meta WHERE key='initial_equity'").fetchone()[0]) == 1000
            tables = db.execute("SELECT name FROM main.sqlite_schema WHERE type='table'").fetchall()
            for (table,) in tables:
                if table not in ("candles", "trading_meta", "system_state") and not table.startswith("sqlite_"):
                    assert db.execute('SELECT COUNT(*) FROM "' + table.replace('"', '""') + '"').fetchone() == (0,), table
            print(f"{profile}: verified standalone restore and {count} preserved candles", flush=True)

    # Read market metadata and the high-water mark from the same journal snapshot.
    with closing(readonly(root / "market.sqlite3")) as journal:
        journal.execute("BEGIN")
        assert journal.execute("SELECT id FROM independent_dispatch").fetchone() == (1,)
        sequence, digest = journal.execute(
            "SELECT sequence,digest FROM observations ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        contracts = journal.execute(
            """SELECT payload FROM observations
               WHERE json_extract(payload,'$.kind')='contracts' ORDER BY sequence DESC LIMIT 1"""
        ).fetchone()
        if contracts:
            contracts = json.loads(contracts[0])
        else:
            main_backup = backup / "main/sqlite" / ACCOUNTS["main"]
            with closing(readonly(main_backup)) as db:
                contracts = {key: json.loads(value) for key, value in db.execute(
                    "SELECT key,value FROM observation_state WHERE key IN ('contracts','venue_contracts')"
                )}
        assert contracts["contracts"]

        for profile, filename in ACCOUNTS.items():
            with closing(readonly(backup / profile / "sqlite" / filename)) as old:
                before, = old.execute("SELECT sequence FROM observation_progress").fetchone()
            fresh = staged / profile / "data" / filename
            with closing(sqlite3.connect(fresh)) as db, db:
                updates = journal.execute(
                    """SELECT payload FROM observations WHERE sequence>? AND sequence<=?
                       AND json_extract(payload,'$.kind')='candles' ORDER BY sequence""",
                    (before, sequence),
                )
                db.executemany("INSERT OR IGNORE INTO candles VALUES(?,?,?,?,?,?,?,?,?,?)", (
                    (symbol, interval, int(row[0]), *(float(value) for value in row[1:6]),
                     float(row[7]), int(row[8]))
                    for (payload,) in updates
                    for symbol, interval, rows in json.loads(payload)["series"]
                    for row in rows
                ))
                db.execute("CREATE TABLE observation_progress (id INTEGER PRIMARY KEY CHECK(id=1), sequence INTEGER NOT NULL, digest TEXT NOT NULL)")
                db.execute("INSERT INTO observation_progress VALUES(1,?,?)", (sequence, digest))
                db.execute("CREATE TABLE observation_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                db.executemany("INSERT INTO observation_state VALUES(?,?)", (
                    (key, json.dumps(contracts.get(key, []))) for key in ("contracts", "venue_contracts")
                ))
    (backup / "reset-checkpoint.json").write_text(json.dumps({"sequence": sequence, "digest": digest}) + "\n")
    print(f"Both accounts start after journal sequence {sequence}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("root", "staged", "backup"):
        parser.add_argument(argument, type=Path)
    args = parser.parse_args()
    reset(args.root, args.staged, args.backup)
