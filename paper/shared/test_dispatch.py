import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

HERE = Path(__file__).parent
PAPER = HERE.parent
NOW = 1_800_000


@pytest.fixture
def comparison(tmp_path):
    roots = {}
    for variant, source in (("B", PAPER / "B"), ("C", PAPER / "runs/C"), ("D", PAPER / "runs/D")):
        root = tmp_path / variant
        shutil.copytree(source, root, ignore=shutil.ignore_patterns("data", "__pycache__", ".pytest_cache"))
        roots[variant] = root
        if variant != "B":
            (root / "data").mkdir()
            subprocess.run([sys.executable, "-m", "scripts.init_v0965_paper",
                            "data/mcore-v0962.db"], check=True, cwd=root, capture_output=True)
    return roots


def deliver(tmp_path, roots, observations, *, check=True):
    capture = tmp_path / "events.jsonl"
    capture.write_text("".join(json.dumps(item) + "\n" for item in observations))
    command = [sys.executable, str(HERE / "dispatch.py"), "--journal", str(tmp_path / "market.sqlite3"),
               "--capture", str(capture)]
    for variant, root in roots.items():
        command.extend(["--" + variant.lower(), str(root)])
    return subprocess.run(command, capture_output=True, check=check, text=True, timeout=30)


def tick(price, at):
    return {"kind": "tick", "symbol": "BTC-SWAP-USDT", "price": price,
            "timestamp": at, "observed": NOW + 100}


def test_paper_engines_receive_same_order_and_resume_with_independent_databases(tmp_path, comparison):
    market = [{"kind": "contracts", "contracts": [{"symbol": "BTC-SWAP-USDT", "price_tick": "0.1"}]},
              {"kind": "candles", "series": [["BTC-SWAP-USDT", "1m",
                                             [[NOW-60_000, 99, 102, 98, 101, 2, 0, 200, 3]]]]},
              {"kind": "clock", "timestamp": NOW},
              tick(101, NOW + 1), tick(100, NOW), tick(102, NOW + 2), tick(103, NOW + 2)]
    result = deliver(tmp_path, comparison, market)
    status = json.loads(result.stdout)
    assert status["sequence"] == 5
    status = json.loads(deliver(tmp_path, comparison, [tick(104, NOW + 3)]).stdout)
    assert status["sequence"] == 6
    for variant, root in comparison.items():
        with sqlite3.connect(root / "data" / "feed-progress.sqlite3") as db:
            assert db.execute("SELECT sequence,digest FROM progress").fetchone() == (6, status["digest"])
        db_name = "paper-b.sqlite3" if variant == "B" else "mcore-v0962.db"
        with sqlite3.connect(root / "data" / db_name) as db:
            assert float(db.execute("SELECT value FROM trading_meta WHERE key='initial_equity'").fetchone()[0]) == 1000
            assert db.execute("SELECT close FROM candles").fetchone() == (101.0,)
            assert db.execute("SELECT COUNT(*) FROM v093_trades").fetchone() == (0,)
    with sqlite3.connect(tmp_path / "market.sqlite3") as db:
        events = db.execute("SELECT sequence,digest,payload,acknowledged FROM observations ORDER BY sequence").fetchall()
    digest = ""
    for sequence, actual, payload, acknowledged in events:
        digest = hashlib.sha256((digest + payload).encode()).hexdigest()
        assert actual == digest and acknowledged == 1


def test_checkpoint_mismatch_refuses_new_observations(tmp_path, comparison):
    deliver(tmp_path, comparison, [tick(101, NOW + 1)])
    with sqlite3.connect(comparison["D"] / "data" / "feed-progress.sqlite3") as db:
        db.execute("DELETE FROM progress")
    result = deliver(tmp_path, comparison, [tick(103, NOW + 2)], check=False)
    assert result.returncode and "checkpoints differ" in result.stderr
    with sqlite3.connect(tmp_path / "market.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM observations").fetchone() == (1,)


def test_unanimous_durable_receipts_recover_lost_dispatcher_ack(tmp_path, comparison):
    deliver(tmp_path, comparison, [tick(101, NOW + 1)])
    with sqlite3.connect(tmp_path / "market.sqlite3") as db:
        db.execute("UPDATE observations SET acknowledged=0 WHERE sequence=1")
    status = json.loads(deliver(tmp_path, comparison, [tick(102, NOW + 2)]).stdout)
    assert status["sequence"] == 2
    with sqlite3.connect(tmp_path / "market.sqlite3") as db:
        assert db.execute("SELECT SUM(acknowledged) FROM observations").fetchone() == (2,)
