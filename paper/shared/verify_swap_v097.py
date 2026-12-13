"""Verify the paper dashboard identity, reset and continuing feed receipts."""

from pathlib import Path
import json
import sqlite3
import sys
import time
from urllib.request import urlopen


def get(port, endpoint):
    with urlopen(f"http://127.0.0.1:{port}{endpoint}", timeout=5) as response:
        return json.load(response)


root, backup = map(Path, sys.argv[1:])
reset = json.loads((backup / "reset-checkpoint.json").read_text())["sequence"]
accounts = {"main": "paper-b.sqlite3", "lab-a": "paper-b.sqlite3",
            "lab-b": "paper-b.sqlite3", "lab-c": "mcore-v0962.db"}
previous = None
for attempt in range(45):
    try:
        receipts = {}
        for profile, filename in accounts.items():
            path = root / "accounts" / profile / "data" / filename
            with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
                receipts[profile], = db.execute("SELECT sequence FROM observation_progress").fetchone()
                if profile not in ("main", "lab-c"):
                    continue
                assert db.execute("SELECT COUNT(*) FROM v093_trades").fetchone() == (0,)
                assert db.execute("SELECT COUNT(*) FROM v093_trade_events").fetchone() == (0,)
                ledger = db.execute("SELECT 1 FROM sqlite_schema WHERE name='v0962_execution_ledger'").fetchone()
                assert bool(ledger) == (profile == "main")
        overview = get(8000, "/api/v093/overview")
        assert overview["strategy_revision"] == "v0965" and overview["equity_usd"] == 1000
        assert get(8000, "/api/v093/trades/history?page=1")["total"] == 0
        assert get(8000, "/api/v093/trades/active")["trades"] == []
        assert get(8000, "/api/engine/status")["running"]
        dashboard = get(8013, "/api/state")
        for profile in ("main", "lab-c"):
            view = dashboard["variants"][profile]
            assert view["metrics"]["equity"] == 1000 and not view["active"] and view["history_count"] == 0
        if previous and all(receipts[p] > max(reset, previous[p]) for p in accounts):
            assert dashboard["feed"]["status"] == "Live"
            print(json.dumps({"equity": {"main": 1000, "lab-c": 1000},
                              "main_slots": overview["slot_limits"], "receipts": receipts}))
            break
        previous = receipts
    except (OSError, sqlite3.Error, AssertionError, KeyError) as error:
        if attempt == 44:
            raise
        print(f"Waiting for paper verification: {type(error).__name__} {error}", flush=True)
    time.sleep(1)
else:
    raise RuntimeError("Not all four paper receipts advanced")
