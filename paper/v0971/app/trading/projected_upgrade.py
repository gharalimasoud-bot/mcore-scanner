"""One-time paper upgrade. Run preview on a backup, apply with service stopped."""
import argparse
from decimal import Decimal
import json
from pathlib import Path
import time

from app.core import database
from app.strategy.native_mode import NATIVE
from app.trading import dynamic, smart_targets as st, hybrid_migration as migration
from app.trading.native_execution import sign_of, net_per_unit
from app.trading.target_audit import read_plan


def historical(row, activation):
    """Counterfactual initial plans only. Never infer historical quotes or fills."""
    symbol, now = row["symbol"], row["opened_at_ms"]
    sign = sign_of(row["direction"])
    entry, qty = row["entry_price"], row["initial_quantity"]
    risk = activation.get("initial_risk") or -qty * net_per_unit(entry, row["initial_stop"], sign)
    rows = [migration.closed_source(symbol, tf, now, st.TF[tf]) for tf in ("15m","1h","4h")]
    daily = migration.load_closed_candles(symbol, "1d", now, limit=30)
    hour = st.TF["1h"]
    ev = migration.compute_evaluation(symbol, (now//hour-1)*hour)
    if not all(rows) or not daily or not ev:
        return {"status": "incomplete_closed_history"}
    # Historical exchange filters were not archived. Record the OHLC precision proxy.
    exponent = min(Decimal(str(p)).normalize().as_tuple().exponent
                   for b in rows[0] for p in (b.open,b.high,b.low,b.close))
    tick = str(Decimal(1).scaleb(exponent))
    prices, details, reason = st.choose_adaptive_targets(
        *rows, daily, ev["target_profile"], entry, sign, qty, risk,
        sign*(ev["long_score"]-ev["short_score"]), now, dynamic={"filled":0}, price_tick=tick)
    return dict(status="planned" if prices else "rejected", as_of=now, inferred_tick=tick,
                targets=prices, target_details=details, reason=reason)


def upgrade(apply=False):
    if not NATIVE or not dynamic.enabled():
        raise RuntimeError("Requires native C2 paper environment")
    with database.get_db() as db:
        records = []
        active = []
        for raw in db.execute("SELECT * FROM v093_trades ORDER BY opened_at_ms"):
            row = dict(raw)
            key = row["trade_id"]
            activation = migration.original(db, row)
            plan = historical(row, activation)
            print(row["symbol"], plan["status"], plan.get("reason"))
            records.append((key, st.TARGET_POLICY, json.dumps(plan, allow_nan=False)))
            if row["status"] != "ACTIVE":
                continue
            prior = dynamic.policy_for(db, key)
            if not prior:
                raise ValueError("Missing dynamic policy for "+key)
            if prior.get("target_policy") == st.TARGET_POLICY:
                continue
            active.append(key)
            if not apply:
                quote = db.execute("SELECT * FROM market_tickers WHERE symbol=?", (row["symbol"],)).fetchone()
                mark = quote["bid" if row["direction"]=="LONG" else "ask"]
                pending = dict(prior, rebuild_pending=st.TARGET_POLICY)
                data, policy = dynamic.prepare(row, activation, read_plan(db,row)["target_methods"],
                    pending, quote["updated_at_ms"], mark, price_tick=plan.get("inferred_tick"))
                n = row["target_index"]
                assert data["targets"][:n] == json.loads(row["targets_json"])[:n]
                assert len(data["targets"]) == n+3 and policy["target_policy"] == st.TARGET_POLICY
                print("Preview", n, data["targets"][n:])
        print("Historical rows", len(records), "active upgrades", len(active))
        if not apply:
            return
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS counterfactual_entry_plans(
            trade_id TEXT, policy TEXT, plan_json TEXT NOT NULL, created_ms INTEGER NOT NULL,
            PRIMARY KEY(trade_id,policy))""")
        stamp = time.time_ns()//1000000
        db.executemany("INSERT OR IGNORE INTO counterfactual_entry_plans VALUES(?,?,?,?)",
                       [(*rec,stamp) for rec in records])
        for key in active:
            prior = dynamic.policy_for(db,key)
            dynamic.store(db,key,dict(prior,rebuild_pending=st.TARGET_POLICY))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    database.DB_PATH = args.database.resolve(strict=True)
    upgrade(args.apply)
