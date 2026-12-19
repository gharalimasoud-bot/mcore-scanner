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
MODULES = ("native_execution", "native_setups", "native_retirement", "dynamic",
           "smart_targets", "paper_risk", "cyclic_exits", "hybrid_migration",
           "recovery", "v093_service")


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
            changed = sorted(k for k in current.keys() | previous.keys()
                             if current.get(k) != previous.get(k))
            stamp = time.time_ns() // 1_000_000 if stamp is None else stamp
            title = current.get("release") if "release" in changed else None
            if not title:
                title = "Strategy · " + ", ".join(Path(k).stem for k in changed[:3])
                if len(changed) > 3:
                    title += f" +{len(changed)-3}"
            code = hashlib.sha256(raw.encode()).hexdigest()[:8]
            label = f"{title} · {code}"
            key = "activated_at_ms:" + label
            if db.execute("SELECT 1 FROM trading_meta WHERE key=?", (key,)).fetchone():
                # Returning to a previous strategy is a new activation.
                label += f" · {stamp}"
            db.execute("INSERT INTO trading_meta(key,value) VALUES(?,?)",
                       ("activated_at_ms:" + label, str(stamp)))
        db.execute("""INSERT INTO trading_meta(key,value) VALUES(?,?)
                      ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (STATE, raw))
        return label
