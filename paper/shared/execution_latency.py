"""Read measured paper executions grouped by engine, event and observation kind."""
import argparse
from contextlib import closing
import json
import math
from pathlib import Path

from storage import ACCOUNTS, connect


PHASES = (
    "venue_to_receipt_ms", "feed_admission_ms", "queue_to_worker_ms",
    "decision_to_execution_write_ms", "execution_write_to_durable_ms",
)


def elapsed(start, end):
    return (end - start) / 1e6 if start is not None and end is not None and end >= start else None


def report(accounts, since_ns):
    result = {}
    for profile, filename in ACCOUNTS.items():
        phases = {}
        with closing(connect(accounts / profile / "data" / filename, False)) as db:
            rows = db.execute("""
                SELECT execution, observation_kind, venue_timestamp_ms, received_ns,
                       journal_admission_ns, worker_started_ns, decision_mark_ns, committed_ns
                FROM paper_execution_latency LEFT JOIN paper_execution_commits USING(sequence)
                WHERE decision_mark_ns >= ?
            """, (since_ns,))
            for execution, kind, venue_ms, received, admission, started, write, durable in rows:
                samples = phases.setdefault((execution, kind), [])
                samples.append((
                    elapsed(None if venue_ms is None else venue_ms * 1_000_000, received),
                    elapsed(received, admission), elapsed(admission, started),
                    elapsed(started, write), elapsed(write, durable),
                ))
        result[profile] = {}
        for execution in ("Entry", "TP", "SL"):
            result[profile][execution] = {
                kind: {
                    "events": len(samples),
                    **{phase: summarize(column)
                       for phase, column in zip(PHASES, zip(*samples))},
                }
                for (event, kind), samples in phases.items() if event == execution
            }
    return result


def summarize(column):
    measured = sorted(value for value in column if value is not None)
    if not measured:
        return {"samples": 0, "p95": None, "max": None}
    return {"samples": len(measured), "p95": measured[math.ceil(0.95 * len(measured)) - 1],
            "max": measured[-1]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", required=True, type=Path)
    parser.add_argument("--since-ns", required=True, type=int, help="Unix nanosecond lower bound")
    args = parser.parse_args()
    print(json.dumps(report(args.accounts, args.since_ns), indent=2))
