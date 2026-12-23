"""Persist native strategy activations independently of equity and trade history."""
import ast
import hashlib
import json
import os
from pathlib import Path
import time

from app.core.database import get_db

STATE = "native_strategy_marker_state_v1"
ROOT = Path(__file__).resolve().parents[1]
MODULES = ("breadth", "native_execution", "native_setups", "native_retirement", "dynamic",
           "smart_targets", "paper_risk", "cyclic_exits", "hybrid_migration",
           "recovery", "v093_service")


RELEASE_PREFIX = "strategy_release:"
# Verified entries from before releases were explicitly tagged for the chart.
HISTORICAL_RELEASES = {
    "v0.980": "v0.980",
    "v0.980-native-main": "v0.980-native-main",
    "C2 adaptive TP1 · e76ec74": "C2 adaptive TP1 · e76ec74",
    "C2 adaptive TP1/2/3 · b86bb1a": "C2 adaptive TP1/2/3 · b86bb1a",
    "Single-use OB · first exit · 1H close · 1a5e0ab": "Single-use OB · first exit · 1H close · 1a5e0ab",
    "C2 Hybrid · ATR floors 1/2/3 · 651267a": "C2 Hybrid · ATR floors 1/2/3 · 651267a",
    "OB retries · 1H body >50% after 15m · badc12a": "OB retries · 1H body >50% after 15m · badc12a",
    "C2 Dynamic · ATR 2/3/4+ · 50/75% exits · swing SL · 3a50fb6": "C2 Dynamic · ATR 2/3/4+ · 50/75% exits · swing SL · 3a50fb6",
    "C2 · Entry-only barrier veto · Keep active TP1 · fa52f11": "C2 · Entry-only barrier veto · Keep active TP1 · fa52f11",
    "C2 · Entry DIR 60–80 inclusive · Setup DIR ≥60 · Ledger corrected · 337b319a": "C2 · Entry DIR 60–80 inclusive · Setup DIR ≥60 · 337b319a",
    "C2 · 75% exits: 4H external swing, 4H/1D OB, previous day/week · 884ef528": "C2 · 75% exits: 4H external swing, 4H/1D OB, previous day/week · 884ef528",
    "Strategy · native_execution, native_setups · ccf7b215": "Exclude stablecoins from setups and entry · 5b064a4",
    "Strategy · paper_risk · 9c608f5f": "BTC SMA50 entry slot allocation · 5e352db",
}


def snapshot_release(revision):
    if revision.startswith(RELEASE_PREFIX):
        return revision.removeprefix(RELEASE_PREFIX) or None
    return HISTORICAL_RELEASES.get(revision)


def signature(root=ROOT):
    files = [root / "trading" / (name + ".py") for name in MODULES]
    for folder in ("signals", "strategy"):
        files.extend((root / folder).glob("*.py"))
    result = {"engine": os.environ.get("MCORE_TARGET_ENGINE", "LEGACY")}
    for path in sorted(files):
        # Exclude source positions, formatting and comments.
        tree = ast.dump(ast.parse(path.read_text(encoding="utf-8")))
        result[str(path.relative_to(root))] = hashlib.sha256(tree.encode()).hexdigest()
    label = root / "trading" / "strategy_release.txt"
    result["release"] = label.read_text(encoding="utf-8").strip() if label.exists() else ""
    return result


def record(current=None, stamp=None):
    current = signature() if current is None else current
    raw = json.dumps(current, sort_keys=True)
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT value FROM trading_meta WHERE key=?", (STATE,)).fetchone()
        if row and row[0] == raw:
            return None
        label = None
        if row:
            previous = json.loads(row[0])
            # Publish only a strategy release explicitly named in strategy_release.txt.
            # A restart or a changed module alone does not establish a strategy change.
            title = current.get("release")
            if title and title != previous.get("release"):
                stamp = time.time_ns() // 1_000_000 if stamp is None else stamp
                code = hashlib.sha256(raw.encode()).hexdigest()[:8]
                label = f"{title} · {code}"
                key = "activated_at_ms:" + RELEASE_PREFIX + label
                if db.execute("SELECT 1 FROM trading_meta WHERE key=?", (key,)).fetchone():
                    label += f" · {stamp}"
                    key = "activated_at_ms:" + RELEASE_PREFIX + label
                db.execute("INSERT INTO trading_meta(key,value) VALUES(?,?)", (key, str(stamp)))
        db.execute("""INSERT INTO trading_meta(key,value) VALUES(?,?)
                      ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (STATE, raw))
        return label
