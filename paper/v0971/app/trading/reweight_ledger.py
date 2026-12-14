"""One-time, offline reconciliation of a copied v0.971 paper database."""
import argparse
import json
from math import isclose, isfinite
import sqlite3
import time

from app.signals.scoring import CRITERIA_WEIGHTS, VALID_STATUSES
from app.strategy.ob_hybrid import score_ob
from app.trading.paper_risk import FEE_RATE
from app.trading.v093_service import (
    RECONSTRUCTED_EQUITY_CUTOFF_KEY, initial_stop_distance, initial_stop_meets_minimum, signal_score_gate,
)

MARKER = "reconciled_at_ms:v0.971-bos-retest-live-entry-hard-loss-reweighted-sl05"


def rescore_direction(raw):
    parts = json.loads(raw)
    updated = {}
    points = available = 0.0
    for key, weight in CRITERIA_WEIGHTS.items():
        if not weight:
            continue
        part = dict(parts[key])
        status = part["status"]
        if status not in VALID_STATUSES - {"INVALID"}:
            raise ValueError(f"Unknown Direction evidence for {key}")
        if status == "MISSING":
            part.update(configured_weight=weight, weight=weight)
        else:
            strength, coverage = part["strength"], part["coverage_fraction"]
            if not (0 <= strength <= 1 and 0 < coverage <= 1):
                raise ValueError(f"Invalid Direction evidence for {key}")
            effective = weight * coverage
            earned = effective * strength
            points += earned
            available += effective
            part.update(configured_weight=weight, weight=round(effective, 4),
                        max_points=round(effective, 4), earned_points=round(earned, 4))
        updated[key] = part
    if not available:
        raise ValueError("No applicable Direction evidence")
    return round(points / available * 100, 2), updated


OLD_OB = dict(zip(score_ob(sweep=True, fvg=True)[1], (20, 20, 15, 10, 10, 15, 10)))


def rescore_setup(setup):
    if setup is None:
        raise ValueError("Original setup record is absent")
    old = json.loads(setup["score_json"])
    if any(old[key] not in (0, points) for key, points in OLD_OB.items()):
        raise ValueError("Invalid OB factor evidence")
    if old["5m_bos"] != 20 or old["5m_displacement"] != 20:
        raise ValueError("Missing BOS or displacement evidence")
    ob, ob_parts = score_ob(
        sweep=bool(old["liquidity_sweep"]), fvg=bool(old["fvg"]),
        m15_confluence=bool(old["15m_confluence"]), h1_confluence=bool(old["1h_confluence"]),
        fresh=bool(old["freshness"]),
    )
    direction, direction_parts = rescore_direction(setup["direction_score_json"])
    return ob, direction, ob_parts, direction_parts


def classify_trade(trade, setup, *, original_chronology=False):
    reasons, missing = [], []
    scores = None
    try:
        scores = rescore_setup(setup)
        qualified, reason = signal_score_gate(*scores[:2])
        if not qualified:
            reasons.append(reason)
    except (ValueError, KeyError, TypeError) as error:
        missing.append(f"Scoring evidence: {error}")
    stop = trade["initial_stop"]
    distance = initial_stop_distance(trade["entry_price"], stop, trade["direction"])
    if stop is None:
        missing.append("Original technical stop absent")
    elif not initial_stop_meets_minimum(distance):
        reasons.append("INVALID_INITIAL_STOP" if distance is None else "STOP_BELOW_0.5_PERCENT")
    if stop is not None:
        try:
            first = json.loads(trade["stop_updates_json"])[0]
            if not isclose(first["stop"], stop, rel_tol=1e-12):
                raise ValueError("Initial stop differs from first stop record")
            if original_chronology and first["timestamp"] > trade["opened_at_ms"]:
                reasons.append("STOP_CONFIRMED_AFTER_ENTRY")
        except (ValueError, KeyError, IndexError, TypeError) as error:
            missing.append(f"Initial stop chronology: {error}")
    result = {
        "trade_id": trade["trade_id"], "status": trade["status"], "reasons": reasons, "missing_evidence": missing,
        "distance_percent": None if distance is None else 100 * distance,
        "ob_score": None if scores is None else scores[0],
        "direction_score": None if scores is None else scores[1],
    }
    return result, scores


def entry_fee(trade):
    return trade["entry_price"] * trade["initial_quantity"] * FEE_RATE


def execution_ledger(db, trade):
    """Use recorded fills; TP events store cumulative closed quantity."""
    remaining = trade["initial_quantity"]
    sign = 1 if trade["direction"] == "LONG" else -1
    fills = []
    fees = 0.0
    for event in db.execute("""SELECT * FROM v093_trade_events WHERE trade_id=?
                             AND pnl IS NOT NULL ORDER BY timestamp_ms,id""", (trade["trade_id"],)):
        detail = json.loads(event["details_json"])
        remaining_after = (trade["initial_quantity"] - detail["closed_quantity"]
                           if event["event_type"].startswith("TP") else 0.0)
        quantity = remaining - remaining_after
        fee = event["price"] * quantity * FEE_RATE
        expected = (event["price"] - trade["entry_price"]) * sign * quantity - fee
        if quantity <= 0 or not isclose(expected, event["pnl"], abs_tol=1e-8):
            raise ValueError(f"Unreconciled exit event {event['id']}")
        fees += fee
        remaining = remaining_after
        fills.append((event["timestamp_ms"], remaining, event["pnl"]))
    if not all(isclose(a, b, abs_tol=1e-8) for a, b in (
        (remaining, trade["remaining_quantity"]), (fees, trade["exit_fees"]),
        (sum(fill[2] for fill in fills) - entry_fee(trade), trade["realized_pnl"]),
    )):
        raise ValueError(f"Unreconciled trade {trade['trade_id']}")
    return trade, fills


def reconstruct_history(db, ledger, initial):
    hours = [row[0] for row in db.execute("SELECT timestamp_ms FROM v093_equity_snapshots ORDER BY timestamp_ms")]
    db.execute("DELETE FROM v093_equity_snapshots")
    omitted = []
    for hour in hours:
        realized = unrealized = 0.0
        for trade, fills in ledger:
            if trade["opened_at_ms"] > hour:
                continue
            realized -= entry_fee(trade)
            remaining = trade["initial_quantity"]
            for stamp, quantity, pnl in fills:
                if stamp > hour:
                    break
                realized += pnl
                remaining = quantity
            if remaining <= 1e-12:
                continue
            price = db.execute("""SELECT close FROM candles
                WHERE symbol=? AND interval='1m' AND timestamp=?""",
                (trade["symbol"], hour - 60_000)).fetchone()
            if price is None or not isfinite(price[0]) or price[0] <= 0:
                omitted.append(hour)
                break
            sign = 1 if trade["direction"] == "LONG" else -1
            unrealized += (price[0] - trade["entry_price"]) * sign * remaining
        else:
            equity = initial + realized + unrealized
            db.execute("""INSERT INTO v093_equity_snapshots
                (timestamp_ms,initial_equity_usd,equity_usd,realized_pnl_usd,unrealized_pnl_usd,change_percent)
                VALUES (?,?,?,?,?,?)""", (hour, initial, equity, realized, unrealized, (equity / initial - 1) * 100))
    if hours:
        db.execute("INSERT INTO trading_meta VALUES (?,?)", (RECONSTRUCTED_EQUITY_CUTOFF_KEY, str(hours[-1])))
    return {"original_hours": len(hours), "reconstructed_hours": len(hours) - len(omitted), "omitted_hours": omitted}


def summary(trades, initial):
    active = [t for t in trades if t["status"] == "ACTIVE"]
    closed = [t for t in trades if t["status"] != "ACTIVE"]
    active_pnl = sum(t["realized_pnl"] for t in active)
    closed_pnl = sum(t["realized_pnl"] for t in closed)
    return {
        "total": len(trades), "active": len(active), "history": len(closed),
        "closed_win_rate": 100 * sum(t["realized_pnl"] > 0 for t in closed) / len(closed) if closed else None,
        "closed_realized_pnl": closed_pnl, "active_realized_pnl": active_pnl,
        "realized_pnl": active_pnl + closed_pnl, "cash_balance": initial + active_pnl + closed_pnl,
        "fees": sum(entry_fee(t) + t["exit_fees"] for t in trades),
        "reserved_margin": sum(t["margin_usd"] for t in active),
        "occupied_slots": sum(not t["capacity_released"] for t in active),
    }


def update_setup_scores(db, ob_id, scores):
    ob, direction, ob_parts, direction_parts = scores
    db.execute("""UPDATE ob_setups SET score=?, direction_score=?, score_json=?, direction_score_json=?
                  WHERE ob_id=?""", (ob, direction, json.dumps(ob_parts), json.dumps(direction_parts), ob_id))


def reconcile(db, now_ms):
    if db.execute("SELECT 1 FROM trading_meta WHERE key=?", (MARKER,)).fetchone():
        raise ValueError("This database has already been reconciled")
    initial = float(db.execute("SELECT value FROM trading_meta WHERE key='initial_equity'").fetchone()[0])
    trades = db.execute("SELECT * FROM v093_trades ORDER BY opened_at_ms,trade_id").fetchall()
    setups = {item["ob_id"]: item for item in db.execute("""SELECT * FROM ob_setups
              WHERE ob_id IN (SELECT ob_id FROM v093_trades)
              OR status IN ('WAITING_5M_CONFIRMATION','WAITING_1M_RETEST')""")}
    retained, removed, ledger, pending = [], [], [], []
    for trade in trades:
        trade_id, ob_id = trade["trade_id"], trade["ob_id"]
        result, scores = classify_trade(trade, setups.get(ob_id))
        if result["reasons"] or result["missing_evidence"]:
            removed.append(result)
            db.execute("DELETE FROM v093_trade_events WHERE trade_id=?", (trade_id,))
            db.execute("DELETE FROM v093_setup_events WHERE ob_id=?", (ob_id,))
            db.execute("DELETE FROM v093_trades WHERE trade_id=?", (trade_id,))
            db.execute("DELETE FROM ob_setups WHERE ob_id=?", (ob_id,))
            continue
        ledger.append(execution_ledger(db, trade))
        retained.append(result)
        update_setup_scores(db, ob_id, scores)
        ob, direction, _, direction_parts = scores
        entry_ob = max(0, ob - max(0, setups[ob_id]["touch_count"] - 1) * 20)
        db.execute("""UPDATE v093_trades SET entry_ob_score=?, direction_score=?, direction_score_json=?
                      WHERE trade_id=?""", (entry_ob, direction, json.dumps(direction_parts), trade_id))
    for ob_id, setup in setups.items():
        if setup["status"] not in ("WAITING_5M_CONFIRMATION", "WAITING_1M_RETEST"):
            continue
        try:
            scores = rescore_setup(setup)
        except (ValueError, KeyError, TypeError) as error:
            status, reason = "REJECTED_SCORE", f"Missing evidence: {error}"
        else:
            update_setup_scores(db, ob_id, scores)
            _, reason = signal_score_gate(*scores[:2])
            status = "REJECTED_SCORE" if reason else setup["status"]
        if setup["expires_at_ms"] <= now_ms:
            status, reason = "EXPIRED", "Original TTL elapsed"
        if status != setup["status"]:
            db.execute("UPDATE ob_setups SET status=? WHERE ob_id=?", (status, ob_id))
            db.execute("""INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json)
                          VALUES(?,'STRATEGY_REVALIDATED',?,?)""",
                       (ob_id, now_ms, json.dumps({"status": status, "reason": reason})))
        pending.append({"ob_id": ob_id, "status": status, "reason": reason})
    history = reconstruct_history(db, ledger, initial)
    db.execute("INSERT INTO trading_meta VALUES (?,?)", (MARKER, str(now_ms)))
    return {"before": summary(trades, initial), "after": summary([trade for trade, _ in ledger], initial),
            "retained": retained, "removed": removed, "pending": pending, "equity_history": history}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", help="Path to an offline database copy")
    args = parser.parse_args()
    with sqlite3.connect(f"file:{args.database}?mode=rw", uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        report = reconcile(db, time.time_ns() // 1_000_000)
        if db.execute("PRAGMA quick_check").fetchall()[0][0] != "ok":
            raise ValueError("Migrated database failed quick_check")
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
