"""Restore recorded closed executions from the verified pre-cleanup paper ledger."""

import argparse
import json
from math import isfinite
from pathlib import Path
import sqlite3
import time

from app.trading.reweight_ledger import (
    MARKER, RECONSTRUCTED_EQUITY_CUTOFF_KEY, classify_trade, entry_fee,
    execution_ledger, summary, update_setup_scores,
)

EXPECTED = {
    "SAPIEN-SWAP-USDT": "8abf685c86614877ab454feb0c4856e2",
    "MIRA-SWAP-USDT": "78dc4be41f5d4807b75f57dc373416e3",
    "ELSA-SWAP-USDT": "04479c527d3d40f8b97948bbfa82be8e",
    "ZETA-SWAP-USDT": "67fff28a13de445090e5972e18219457",
    "NEWT-SWAP-USDT": "56968a90f38d4b52b1e2cba4dabcaf25",
}
RESTORATION = "restored_compatible_trades_v0971"


def _copy_rows(db, source, table, column, value):
    for row in source.execute(f"SELECT * FROM {table} WHERE {column}=?", (value,)):
        names = ",".join(row.keys())
        params = ",".join("?" for _ in row)
        db.execute(f"INSERT INTO {table}({names}) VALUES({params})", tuple(row))


def _update_equity_points(db, restored):
    reconstructed, unavailable = [], []
    for row in db.execute("SELECT * FROM v093_equity_snapshots ORDER BY timestamp_ms").fetchall():
        hour = row["timestamp_ms"]
        delta_realized = delta_unrealized = 0.0
        for trade, fills in restored:
            if hour < trade["opened_at_ms"]:
                continue
            delta_realized -= entry_fee(trade)
            remaining = trade["initial_quantity"]
            for stamp, quantity, pnl in fills:
                if stamp > hour:
                    break
                delta_realized += pnl
                remaining = quantity
            if remaining > 1e-12:
                candle = db.execute("""SELECT close FROM candles
                    WHERE symbol=? AND interval='1m' AND timestamp=?""",
                    (trade["symbol"], hour - 60_000)).fetchone()
                if candle is None or not isfinite(candle["close"]) or candle["close"] <= 0:
                    unavailable.append(hour)
                    break
                sign = 1 if trade["direction"] == "LONG" else -1
                delta_unrealized += (candle["close"] - trade["entry_price"]) * sign * remaining
        else:
            if delta_realized == delta_unrealized == 0:
                continue
            total = row["equity_usd"] + delta_realized + delta_unrealized
            db.execute("""UPDATE v093_equity_snapshots
                SET equity_usd=?, realized_pnl_usd=realized_pnl_usd+?,
                    unrealized_pnl_usd=unrealized_pnl_usd+?, change_percent=?
                WHERE timestamp_ms=?""",
                (total, delta_realized, delta_unrealized,
                 (total / row["initial_equity_usd"] - 1) * 100, hour))
            reconstructed.append(hour)
    if reconstructed:
        db.execute("""INSERT INTO trading_meta VALUES (?,?)
            ON CONFLICT(key) DO UPDATE SET value=MAX(CAST(value AS INTEGER),CAST(excluded.value AS INTEGER))""",
            (RECONSTRUCTED_EQUITY_CUTOFF_KEY, str(reconstructed[-1])))
    return {"updated_hours": reconstructed, "unadjusted_missing_marks": unavailable}


def restore(db, source, now_ms):
    previous = db.execute("SELECT value FROM trading_meta WHERE key=?", (RESTORATION,)).fetchone()
    if previous:
        return json.loads(previous[0])
    removal = db.execute("SELECT value FROM trading_meta WHERE key=?", (MARKER,)).fetchone()
    if removal is None:
        raise ValueError("Current paper ledger has no prior reconciliation timestamp")
    removed_at = int(removal[0])
    originals = source.execute("SELECT * FROM v093_trades ORDER BY opened_at_ms,trade_id").fetchall()
    original_compatible = current_compatible = 0
    candidates = []
    for trade in originals:
        setup = source.execute("SELECT * FROM ob_setups WHERE ob_id=?", (trade["ob_id"],)).fetchone()
        result, scores = classify_trade(trade, setup)
        prior, _ = classify_trade(trade, setup, original_chronology=True)
        if not result["reasons"] and not result["missing_evidence"]:
            current_compatible += 1
        if not prior["reasons"] and not prior["missing_evidence"]:
            original_compatible += 1
        if (not result["reasons"] and not result["missing_evidence"]
                and prior["reasons"] == ["STOP_CONFIRMED_AFTER_ENTRY"]
                and not prior["missing_evidence"]):
            candidates.append((trade, setup, result, scores))
    if (len(originals), original_compatible, current_compatible) != (61, 6, 11):
        raise ValueError("Unexpected compatibility totals for the approved snapshot")
    if {t["symbol"]: t["trade_id"] for t, *_ in candidates} != EXPECTED:
        raise ValueError("Computed restoration IDs differ from the approved candidates")
    initial = float(db.execute("SELECT value FROM trading_meta WHERE key='initial_equity'").fetchone()[0])
    before = db.execute("SELECT * FROM v093_trades").fetchall()
    restored_ledgers, outcomes = [], []
    for trade, setup, result, scores in candidates:
        trade_id, ob_id = trade["trade_id"], trade["ob_id"]
        old_trade, fills = execution_ledger(source, trade)
        outcome = dict(result, symbol=trade["symbol"], prior_status=trade["status"],
                       entry_ms=trade["opened_at_ms"], initial_stop_ms=json.loads(trade["stop_updates_json"])[0]["timestamp"],
                       original_direction_score=setup["direction_score"], original_ob_score=setup["score"],
                       recorded_net_pnl=trade["realized_pnl"])
        if trade["status"] == "ACTIVE":
            # The live book table stores one latest record per symbol. Candle OHLC
            # cannot replay the executable 25% hard loss or live fallback stop.
            start = removed_at // 60_000 * 60_000
            end = now_ms // 60_000 * 60_000
            count = db.execute("""SELECT count(*) FROM candles
                WHERE symbol=? AND interval='1m' AND timestamp>=? AND timestamp<?""",
                (trade["symbol"], start, end)).fetchone()[0]
            outcomes.append(dict(outcome, result="UNRESOLVED_REPLAY",
                                 reason="Historical executable bid/ask sequence unavailable",
                                 closed_minutes_available=count, closed_minutes_expected=(end - start) // 60_000))
            continue
        if trade["remaining_quantity"] != 0 or trade["closed_at_ms"] is None or not fills:
            raise ValueError(f"Closed trade {trade_id} has no complete recorded execution history")
        if db.execute("SELECT 1 FROM v093_trades WHERE trade_id=? OR ob_id=?", (trade_id, ob_id)).fetchone():
            raise ValueError(f"Restoration would duplicate trade {trade_id}")
        _copy_rows(db, source, "ob_setups", "ob_id", ob_id)
        _copy_rows(db, source, "v093_trades", "trade_id", trade_id)
        _copy_rows(db, source, "v093_trade_events", "trade_id", trade_id)
        _copy_rows(db, source, "v093_setup_events", "ob_id", ob_id)
        update_setup_scores(db, ob_id, scores)
        ob, direction, _, direction_parts = scores
        entry_ob = max(0, ob - max(0, setup["touch_count"] - 1) * 20)
        db.execute("""UPDATE v093_trades SET entry_ob_score=?, direction_score=?, direction_score_json=?
                   WHERE trade_id=?""", (entry_ob, direction, json.dumps(direction_parts), trade_id))
        restored_ledgers.append((old_trade, fills))
        outcomes.append(dict(outcome, result="RESTORED_RECORDED_CLOSED", final_status=trade["status"],
                             net_pnl=trade["realized_pnl"], fees=entry_fee(trade) + trade["exit_fees"],
                             closed_at_ms=trade["closed_at_ms"], recorded_fills=len(fills)))
    history = _update_equity_points(db, restored_ledgers)
    after = db.execute("SELECT * FROM v093_trades").fetchall()
    preserved = {row["trade_id"]: dict(row) for row in after}
    if any(preserved[row["trade_id"]] != dict(row) for row in before):
        raise ValueError("A trade already present in the paper ledger changed")
    report = {"snapshot_total": len(originals), "compatible_before": original_compatible,
              "compatible_after": current_compatible, "removed_at_ms": removed_at,
              "before": summary(before, initial), "after": summary(after, initial),
              "equity_history": history, "candidates": outcomes}
    db.execute("INSERT INTO trading_meta VALUES (?,?)", (RESTORATION, json.dumps(report, allow_nan=False)))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("original", type=Path)
    args = parser.parse_args()
    with sqlite3.connect(args.database.resolve().as_uri() + "?mode=rw", uri=True) as db, \
         sqlite3.connect(args.original.resolve().as_uri() + "?mode=ro", uri=True) as source:
        db.row_factory = source.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        report = restore(db, source, time.time_ns() // 1_000_000)
        if db.execute("PRAGMA quick_check").fetchall()[0][0] != "ok":
            raise ValueError("Restored database failed quick_check")
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
