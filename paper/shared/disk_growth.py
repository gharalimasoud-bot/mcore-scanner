"""Report net filesystem and market journal growth without modifying market data."""
import argparse
import json
from pathlib import Path
import shutil
import time

GIB = 1024 ** 3
DAY = 86400
WINDOW = 7 * DAY


def status(previous, current):
    elapsed = current[0] - previous[0] if previous else 0
    if elapsed < DAY:
        return "Collecting a 24-hour growth baseline", False
    disk_rate = (current[1] - previous[1]) * DAY / elapsed
    journal_rate = (current[3] - previous[3]) * DAY / elapsed
    margin = max(0, current[2] - 5 * GIB)
    runway = margin / disk_rate if disk_rate > 0 else None
    forecast = f"{runway:.1f} days to 5 GiB free" if runway is not None else "no projected decline in free space"
    return (f"Disk growth {disk_rate / GIB:+.3f} GiB/day, journal allocation "
            f"{journal_rate / GIB:+.3f} GiB/day, {forecast} "
            f"over a {elapsed / DAY:.1f}-day sample"), runway is not None and runway <= 30


def run(journal, state):
    usage = shutil.disk_usage(journal.parent)
    allocation = journal.stat().st_blocks * 512
    try:
        allocation += journal.with_name(journal.name + "-wal").stat().st_blocks * 512
    except FileNotFoundError:
        pass
    now = time.time()
    current = [now, usage.used, usage.free, allocation]
    history = json.loads(state.read_text()) if state.exists() else []
    history = [sample for sample in history if now - WINDOW <= sample[0] < now]
    message, warning = status(history[0] if history else None, current)
    warning = warning or usage.free <= 5 * GIB
    print(f"<{4 if warning else 6}>{usage.free / GIB:.2f} GiB free, "
          f"{allocation / GIB:.3f} GiB journal allocation. {message}.", flush=True)
    upcoming = state.with_suffix(".tmp")
    upcoming.write_text(json.dumps([*history[-167:], current]))
    upcoming.replace(state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    args = parser.parse_args()
    run(args.journal, args.state)
