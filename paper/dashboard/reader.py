"""Read-only, cached projections over the four paper accounts and market journal."""
from collections import Counter, defaultdict
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import subprocess
import time

from metrics import FEE, TARGET, VOID, equity_curve, make_trade, summarize

PATHS = {profile: (profile, "mcore-v0962.db" if profile == "lab-c" else "paper-b.sqlite3")
         for profile in ("main", "lab-a", "lab-b", "lab-c")}
SIGNAL_STATES = ("WAITING_5M_CONFIRMATION", "WAITING_1M_RETEST")


def identity(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


@contextmanager
def read(path):
    path = path.resolve()
    uri = path.as_uri() + "?mode=ro"
    wal = path.with_name(path.name + "-wal")
    db = sqlite3.connect(uri, uri=True, timeout=1.5)
    checkpoint = None
    try:
        try:
            db.execute("PRAGMA schema_version").fetchone()
        except sqlite3.OperationalError:
            db.close()
            # A checkpointed WAL-mode file can lack its shared-memory sidecar.
            # On the service's read-only mount SQLite cannot create it. Read
            # the main file only while its identity and no-WAL state are stable.
            if wal.exists() or not path.is_file():
                raise
            checkpoint = identity(path)
            db = sqlite3.connect(uri + "&immutable=1", uri=True, timeout=1.5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db
        if checkpoint is not None and (wal.exists() or identity(path) != checkpoint):
            raise sqlite3.OperationalError("Checkpoint changed during read")
    finally:
        db.close()


def millisecond():
    return time.time_ns() // 1_000_000


def engine_state():
    try:
        result = subprocess.run(["systemctl", "show", "mcore-v097-feed.service", "--property=ActiveState",
                                 "--value"], capture_output=True, text=True, timeout=2, check=True)
        return result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def contents(db, query, args=()):
    return [dict(row) for row in db.execute(query, args)]


def grouped(rows, key):
    result = defaultdict(list)
    for row in rows:
        result[row[key]].append(row)
    return result


class Reader:
    def __init__(self, root: Path, cache_seconds=20):
        self.root = root.resolve()
        self.market = self.root / "market.sqlite3"
        self.data = self.root / "accounts"
        self.last_sequence = 0
        self.last_tick = None
        self.prices = {}
        self.slow = {}
        self.cache_seconds = cache_seconds
        self.poll_number = 0

    def feed(self, state, now):
        acknowledgments = {}
        issues = {}
        try:
            with read(self.market) as db:
                anchor = db.execute("SELECT sequence,acknowledged FROM observations ORDER BY sequence DESC LIMIT 1").fetchone()
                expected = anchor["sequence"] - int(not anchor["acknowledged"]) if anchor else 0
        except sqlite3.Error:
            expected = 0
        for variant, (folder, _) in PATHS.items():
            try:
                with read(self.data / folder / "data/feed-progress.sqlite3") as db:
                    row = db.execute("SELECT sequence,digest FROM progress WHERE id=1").fetchone()
                    acknowledgments[variant] = dict(row) if row else None
            except sqlite3.Error:
                acknowledgments[variant] = None
        try:
            with read(self.market) as db:
                head = db.execute("SELECT sequence,acknowledged FROM observations ORDER BY sequence DESC LIMIT 1").fetchone()
                if not head:
                    raise ValueError("Feed journal is empty")
                confirmed = head["sequence"] - int(not head["acknowledged"])
                for variant, receipt in acknowledgments.items():
                    if receipt is None:
                        issues[variant] = "Receipt unavailable"
                        continue
                    digest = db.execute("SELECT digest FROM observations WHERE sequence=?", (receipt["sequence"],)).fetchone()
                    # A receipt read may race a new publication. Its digest is
                    # still checked against the journal, with one event in flight.
                    if not digest or digest[0] != receipt["digest"]:
                        issues[variant] = "Receipt mismatch"
                    elif receipt["sequence"] < expected - 1:
                        issues[variant] = "Waiting for acknowledgment"
                lower = self.last_sequence or max(0, confirmed - 30000)
                if self.last_sequence > confirmed:
                    self.prices.clear()
                    lower = max(0, confirmed - 30000)
                for row in db.execute("""SELECT payload FROM observations
                        WHERE sequence>? AND sequence<=? AND json_extract(payload,'$.kind')='tick'
                        ORDER BY sequence""", (lower, confirmed)):
                    tick = json.loads(row["payload"])
                    self.prices[tick["symbol"]] = (tick["price"], tick["timestamp"])
                    self.last_tick = max(self.last_tick or 0, tick["timestamp"])
                self.last_sequence = confirmed
        except (sqlite3.Error, ValueError):
            return {"status": "Unavailable", "sync": "Unknown", "service": state,
                    "tick_at": None, "sequence": None, "engines": {v: {"state": "Unknown", "sequence": None} for v in PATHS}}
        fresh = self.last_tick is not None and 0 <= now - self.last_tick < 25_000
        health = "Live" if state == "active" and fresh else "Stale" if state == "active" else "Offline" if state else "Unknown"
        return {"status": health, "sync": "Checking" if issues else "Synchronized",
                "service": state, "tick_at": self.last_tick, "sequence": confirmed,
                "engines": {v: {"state": issues.get(v) or ("Running" if health == "Live" else health),
                                "sequence": r["sequence"] if r else None} for v, r in acknowledgments.items()}}

    def account(self, variant, path, now):
        with read(path) as db:
            initial_row = db.execute("SELECT value FROM trading_meta WHERE key='initial_equity'").fetchone()
            initial = float(initial_row[0]) if initial_row else None
            signals = contents(db, """SELECT * FROM ob_setups
                        WHERE status IN (?,?) ORDER BY created_at_ms DESC,ob_id DESC""", SIGNAL_STATES)
            records = contents(db, "SELECT * FROM v093_trades ORDER BY opened_at_ms DESC,trade_id")
            event_groups = grouped(contents(db, "SELECT * FROM v093_trade_events ORDER BY id"), "trade_id")
            executions, rates = {}, {}
            ledger = db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='v0962_execution_ledger'"
            ).fetchone() is not None
            if ledger:
                executions = grouped(contents(db, "SELECT * FROM v0962_execution_ledger ORDER BY timestamp_ms,id"), "trade_id")
                rates = dict(db.execute("SELECT trade_id,fee_rate FROM v0962_trade_accounting"))
            trades = [make_trade(row, ledger, executions.get(row["trade_id"], []),
                                 event_groups.get(row["trade_id"], []), rates.get(row["trade_id"], FEE))
                      for row in records]

            def candle_mark(symbol, stamp):
                row = db.execute("""SELECT close,timestamp FROM candles WHERE symbol=? AND interval='1m'
                                AND timestamp<=? ORDER BY timestamp DESC LIMIT 1""", (symbol, stamp - 60_000)).fetchone()
                if row and stamp - row["timestamp"] <= 180_000:
                    return row["close"]
                return None

            active = [trade for trade in trades if trade.active]
            marks = {}
            for trade in active:
                symbol = trade.row["symbol"]
                tick = self.prices.get(symbol)
                marks[symbol] = tick[0] if tick and 0 <= now - tick[1] < 30_000 else candle_mark(symbol, now)
            cached = self.slow.get(variant)
            # Only rebuild the sampled history when the minute or fill counts advance.
            newest_event = db.execute("SELECT MAX(id) FROM v093_trade_events").fetchone()[0]
            key = (now // 60_000, newest_event, len(trades), sum(len(t.fills) for t in trades))
            if cached and cached[0] == key:
                curve = cached[1]
            else:
                start = db.execute("SELECT MIN(timestamp_ms) FROM v093_equity_snapshots").fetchone()[0]
                if trades:
                    first_open = min(t.row["opened_at_ms"] for t in trades)
                    start = min(start, first_open - 1) if start is not None else first_open - 1
                end = now // 60_000 * 60_000
                step = max(60_000, ((max(0, end - (start or end)) // 359 + 59_999) // 60_000) * 60_000)
                timestamps = list(range(start, end + 1, step)) if start is not None else []
                curve = equity_curve(trades, timestamps, initial, candle_mark)
                self.slow[variant] = (key, curve)

            statistics = summarize(trades, initial, marks, curve)
            if statistics["equity"] is not None and curve and statistics["drawdown"] is not None:
                peak = max([initial] + [v for _, v in curve if v is not None])
                if peak:
                    statistics["drawdown"] = max(statistics["drawdown"], (peak - statistics["equity"]) / peak * 100)
            current_curve = curve + [[now, statistics["equity"]]]
            targets = Counter()
            for trade in trades:
                event_rows = event_groups.get(trade.row["trade_id"], [])
                seen = {int(match[1]) for event in event_rows if (match := TARGET.fullmatch(event["event_type"]))}
                targets.update(seen)
            entries = []
            history = []
            for trade in trades:
                row = trade.row
                gross, net, fees, remaining = trade.values()
                events = event_groups.get(row["trade_id"], [])
                view = {k: row.get(k) for k in ("symbol", "direction", "status", "opened_at_ms", "closed_at_ms", "entry_price",
                        "stop_loss", "initial_stop", "margin_usd", "target_index", "cycle_number", "remaining_quantity",
                        "entry_ob_score", "direction_score")}
                view.update(id=row["trade_id"], gross=gross, net=net, fees=fees, rr=trade.rr(net),
                            entry_fee=trade.entry_fee,
                            exit_fees=sum(fill.fee for fill in trade.fills) if trade.complete else None,
                            mark=marks.get(row["symbol"]), targets=json.loads(row["targets_json"] or "[]"),
                            unrealized=trade.unrealized(marks.get(row["symbol"]), remaining) if trade.active else None,
                            events=[{k: e[k] for k in ("event_type", "timestamp_ms", "price", "pnl")} for e in events],
                            voided=row["status"] == VOID, accounting_complete=trade.complete)
                (entries if trade.active else history).append(view)
            history.sort(key=lambda t: (t["closed_at_ms"] or 0, t["id"]), reverse=True)
            signal_view = [
                dict(id=r["ob_id"], **{k: r.get(k) for k in ("symbol", "direction", "status", "score", "direction_score",
                     "created_at_ms", "expires_at_ms", "entry", "ob_low", "ob_high", "five_min_confirmed_at_ms",
                     "breakout_close_ms", "retest_confirmed_at_ms")})
                for r in signals
            ]
        return {"metrics": statistics, "curve": current_curve, "signals": signal_view, "active": entries,
                "targets": {str(k): v for k, v in sorted(targets.items())},
                "history_count": len(history),
                "accounting_gaps": sum(not t.complete for t in trades), "history": history}

    def snapshot(self):
        now = millisecond()
        feed = self.feed(engine_state(), now)
        results = {}
        for variant, (folder, name) in PATHS.items():
            try:
                results[variant] = self.account(variant, self.data / folder / "data" / name, now)
            except (sqlite3.Error, ValueError, KeyError) as error:
                print(f"{variant} snapshot unavailable: {error}", flush=True)
                results[variant] = {"error": "Source temporarily unavailable"}
        return {"timestamp": now, "feed": feed, "variants": results}
