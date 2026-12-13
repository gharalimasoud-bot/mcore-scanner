import hashlib
import json
import os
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
    template_path = os.environ.get("MCORE_TEST_ACCOUNTS")
    if not template_path:
        pytest.skip("Run paper/verify-v097.sh with the pinned M-CORE checkout to stage all accounts")
    template = Path(template_path)
    accounts = tmp_path / "accounts"
    accounts.mkdir()
    for variant in ("main", "lab-a", "lab-b", "lab-c"):
        source = template / variant
        root = accounts / variant
        shutil.copytree(source, root, ignore=shutil.ignore_patterns("data", "__pycache__", ".pytest_cache"))
        roots[variant] = root
        if variant == "main":
            (root / "data").mkdir()
            subprocess.run([sys.executable, "-m", "scripts.init_v0965_paper",
                            "data/paper-b.sqlite3"], check=True, cwd=root, capture_output=True)
    return roots


def deliver(tmp_path, roots, observations, *, check=True):
    capture = tmp_path / "events.jsonl"
    capture.write_text("".join(json.dumps(item) + "\n" for item in observations))
    command = [sys.executable, str(HERE / "dispatch.py"), "--journal", str(tmp_path / "market.sqlite3"),
               "--capture", str(capture), "--accounts", str(roots["main"].parent)]
    return subprocess.run(command, capture_output=True, check=check, text=True, timeout=30)


def tick(price, at):
    return {"kind": "tick", "symbol": "BTC-SWAP-USDT", "price": price,
            "timestamp": at, "observed": NOW + 100}


def test_hot_journal_delivery_matches_sqlite_after_eviction(tmp_path, monkeypatch):
    import asyncio
    import dispatch

    monkeypatch.setattr(dispatch, "HOT_JOURNAL_ROWS", 2)

    async def verify():
        feed = dispatch.Feed(tmp_path / "market.sqlite3")
        try:
            items = [tick(100, NOW), tick(101, NOW + 1), {"kind": "clock", "timestamp": NOW + 2},
                     tick(102, NOW + 3), tick(103, NOW + 4)]
            assert await feed.publish_many(items) == 5
            assert list(feed.hot_rows) == [4, 5]
            assert [row[0] for row in feed.delivery_batch(0)] == [1, 2]
            assert [row[0] for row in feed.delivery_batch(2)] == [3]
            cached = feed.delivery_batch(3)
            feed.hot_rows.clear()
            assert cached == feed.delivery_batch(3)
        finally:
            await feed.close()

    asyncio.run(verify())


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
        db_name = "paper-b.sqlite3" if variant != "lab-c" else "mcore-v0962.db"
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


def test_legacy_checkpoint_mismatch_refuses_migration(tmp_path, comparison):
    deliver(tmp_path, comparison, [tick(101, NOW + 1)])
    with sqlite3.connect(tmp_path / "market.sqlite3") as db:
        db.execute("DELETE FROM independent_dispatch")
    with sqlite3.connect(comparison["lab-c"] / "data" / "feed-progress.sqlite3") as db:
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


def test_main_dashboard_lab_and_legacy_features(tmp_path, comparison):
    deliver(tmp_path, comparison, [{"kind": "contracts", "contracts": []}, {"kind": "clock", "timestamp": NOW}])
    checks = """
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from io import BytesIO
from app.main import app

with TestClient(app) as client:
    home = client.get("/")
    assert home.status_code == 200 and 'data-page="lab"' in home.text
    assert home.text.index('data-page="history"') < home.text.index('data-page="lab"')
    assert '/comparison/' in home.text and 'const chartEnabled = true;' in home.text
    overview = client.get("/api/v093/overview").json()
    assert overview["strategy_revision"] == "v0965" and overview["equity_usd"] == 1000
    assert overview["slot_limits"] == {"LONG": 5, "SHORT": 5}
    assert client.get("/api/v093/trades/history?page=1").json()["total"] == 0
    assert client.get("/api/v093/setups/history?page=1").json()["total"] == 0
    assert client.get("/chart").status_code == 200
    assert client.get("/api/chart/trade/missing").status_code == 404
    response = client.get("/api/v961/history/export")
    assert response.status_code == 200
    assert "TP Records" in load_workbook(BytesIO(response.content), read_only=True).sheetnames
"""
    result = subprocess.run([sys.executable, "-c", checks], cwd=comparison["main"], text=True,
                            env={**os.environ, "MCORE_PAPER_SHARED_FEED": "1"}, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("variant", "thresholds"), [
    ("main", (70, 60)), ("lab-a", (65, 60)), ("lab-b", (70, 65)),
])
def test_deployed_profiles_select_correct_thresholds(comparison, variant, thresholds):
    code = ("import json; from app.trading.paper_profile import DIRECTION_MINIMUM, OB_MINIMUM_EXCLUSIVE; "
            "from app.watchlist.service import THRESHOLD; assert THRESHOLD == DIRECTION_MINIMUM; "
            "print(json.dumps([DIRECTION_MINIMUM, OB_MINIMUM_EXCLUSIVE]))")
    result = subprocess.run([sys.executable, "-c", code], cwd=comparison[variant], text=True, check=True,
                            env={**os.environ, "MCORE_PAPER_PROFILE": variant}, capture_output=True, timeout=30)
    assert tuple(json.loads(result.stdout)) == thresholds


def test_feed_resumes_after_all_four_account_caches_are_pruned(tmp_path, comparison):
    from storage import ACCOUNTS, KEEP, prune_step

    symbol = "BTC-SWAP-USDT"
    duration = 60_000
    candle = lambda stamp: [stamp, 99, 102, 98, 101, 2, 0, 200, 3]
    rows = [candle(i * duration) for i in range(KEEP["1m"] + 3)]
    before = json.loads(deliver(tmp_path, comparison, [
        {"kind": "candles", "series": [[symbol, "1m", rows]]},
    ]).stdout)
    for variant, root in comparison.items():
        with sqlite3.connect(root / "data" / ACCOUNTS[variant]) as db:
            assert prune_step(db, ("", ""), True) == ((symbol, "1m"), 3)
            assert db.execute("SELECT MIN(timestamp) FROM candles").fetchone() == (3 * duration,)
    stamp = rows[-1][0] + duration
    after = json.loads(deliver(tmp_path, comparison, [
        {"kind": "candles", "series": [[symbol, "1m", [candle(stamp)]]]},
    ]).stdout)
    assert after["sequence"] == before["sequence"] + 1
    for variant, root in comparison.items():
        with sqlite3.connect(root / "data" / ACCOUNTS[variant]) as db:
            assert db.execute("SELECT COUNT(*),MAX(timestamp) FROM candles").fetchone() == (KEEP["1m"] + 1, stamp)
        with sqlite3.connect(root / "data" / "feed-progress.sqlite3") as db:
            assert db.execute("SELECT sequence,digest FROM progress").fetchone() == (after["sequence"], after["digest"])
    with sqlite3.connect(tmp_path / "market.sqlite3") as db:
        payload = db.execute("SELECT payload FROM observations WHERE sequence=?", (before["sequence"],)).fetchone()[0]
        assert json.loads(payload)["series"][0][2] == rows


def test_archive_keeps_audit_history_and_allows_worker_restart(tmp_path, comparison, monkeypatch):
    import journal_archive

    monkeypatch.setattr(journal_archive, "TICK_WARMUP", 2)
    candle = [NOW - 60_000, 99, 102, 98, 101, 2, 0, 200, 3]
    capture = [{"kind": "candles", "series": [["BTC-SWAP-USDT", "1m", [candle]]]},
               tick(101, NOW + 1), tick(102, NOW + 2), tick(103, NOW + 3)]
    before = json.loads(deliver(tmp_path, comparison, capture).stdout)
    journal = tmp_path / "market.sqlite3"
    accounts = tmp_path / "accounts"
    with sqlite3.connect(journal) as db:
        original = list(journal_archive.replay_rows(db))
    lagging = comparison["lab-c"] / "data" / "feed-progress.sqlite3"
    with sqlite3.connect(lagging) as db:
        db.execute("UPDATE progress SET sequence=sequence-1")
    with pytest.raises(RuntimeError, match="blocked by lab-c"):
        journal_archive.compact(journal, accounts, 1)
    with sqlite3.connect(lagging) as db:
        db.execute("UPDATE progress SET sequence=sequence+1")
    assert journal_archive.compact(journal, accounts, 1) == 2
    assert journal_archive.compact(journal, accounts, 1) == 0
    with sqlite3.connect(journal) as db:
        assert [tuple(row) for row in journal_archive.replay_rows(db)] == original
        assert db.execute("SELECT * FROM archived_candle_watermarks").fetchall() == [
            ("BTC-SWAP-USDT", "1m", NOW - 60_000)
        ]
    after = json.loads(deliver(tmp_path, comparison, [tick(104, NOW + 4)]).stdout)
    assert after["sequence"] == before["sequence"] + 1
    with sqlite3.connect(journal) as db:
        assert list(journal_archive.replay_rows(db))[-1][:2] == (after["sequence"], after["digest"])
        db.execute("UPDATE observation_archive SET digest='damaged'")
        with pytest.raises(RuntimeError, match="Archive anchor differs"):
            list(journal_archive.replay_rows(db))


def test_online_archive_keeps_lagging_checkpoint_and_unacknowledged_tail(tmp_path, comparison, monkeypatch):
    import fcntl
    import journal_archive

    monkeypatch.setattr(journal_archive, "TICK_WARMUP", 2)
    deliver(tmp_path, comparison, [tick(100 + index, NOW + index) for index in range(1, 8)])
    journal = tmp_path / "market.sqlite3"
    with sqlite3.connect(journal) as db:
        digest = db.execute("SELECT digest FROM observations WHERE sequence=3").fetchone()[0]
        db.execute("UPDATE observations SET acknowledged=0 WHERE sequence=7")
    with sqlite3.connect(comparison["lab-c"] / "data" / "feed-progress.sqlite3") as db:
        db.execute("UPDATE progress SET sequence=3,digest=?", (digest,))
    with journal.with_suffix(".lock").open("a") as live:
        fcntl.flock(live, fcntl.LOCK_EX)
        assert journal_archive.compact(journal, tmp_path / "accounts", 1, online=True) == 2
    with sqlite3.connect(journal) as db:
        assert db.execute("SELECT MIN(sequence) FROM observations").fetchone() == (3,)
        assert list(journal_archive.replay_rows(db))[-1][3] == 0


def test_stalled_lab_load_crash_restore_and_synchronized_rollback(tmp_path, comparison, monkeypatch):
    import asyncio
    import signal
    import time

    import backup
    import journal_archive
    from dispatch import Feed

    journal = tmp_path / "market.sqlite3"
    accounts = tmp_path / "accounts"
    monkeypatch.setattr(journal_archive, "TICK_WARMUP", 2)
    monkeypatch.setattr(backup, "check_space", lambda *_: None)

    async def verify():
        feed = Feed(journal, max_lag=4096)
        try:
            await feed.start(comparison)
            await feed.publish(tick(100, NOW))
            await asyncio.wait_for(feed.drain(), 10)
            lab = feed.processes["lab-c"]
            os.kill(lab.pid, signal.SIGSTOP)
            deadline = time.monotonic() + 1
            index = 0
            while index < 4096 and (index < 3000 or time.monotonic() < deadline):
                index += 1
                await feed.publish({**tick(100, NOW + index), "observed": NOW + 5000})
            await asyncio.wait_for(feed.wait_for(lambda: feed.checkpoints["main"] == index + 1), 20)
            assert feed.checkpoints["lab-c"] == 1
            assert journal_archive.compact(journal, accounts, 1, online=True) == 0
            staging = tmp_path / "restore"
            staging.mkdir()
            equity = Path("accounts/main/data/overview-equity.sqlite3")
            with sqlite3.connect(tmp_path / equity) as db:
                db.execute("CREATE TABLE hourly_snapshots(timestamp_ms)")
                db.execute("INSERT INTO hourly_snapshots VALUES(?)", (NOW,))
            tail, files = backup.copy_databases(tmp_path, staging)
            assert equity in files
            backup.verify_restore(staging, files, tail)
            with sqlite3.connect(staging / equity) as db:
                assert db.execute("SELECT timestamp_ms FROM hourly_snapshots").fetchone() == (NOW,)
            lab.kill()
            await asyncio.wait_for(feed.drain(), 30)
            assert feed.sequence == index + 1
            assert len(set(feed.checkpoints.values())) == 1
        finally:
            await feed.close()

        rollback = Feed(journal, synchronized=True)
        try:
            await asyncio.wait_for(rollback.start(comparison), 10)
            before = rollback.sequence
            await asyncio.wait_for(rollback.publish({"kind": "clock", "timestamp": NOW + 6000}), 10)
            assert rollback.acknowledged == before + 1
        finally:
            await rollback.close()

    asyncio.run(verify())


@pytest.mark.parametrize("committed", [False, True])
def test_atomic_checkpoint_and_execution_samples_survive_process_death(tmp_path, committed):
    import signal
    from execution_latency import summarize

    db_path = tmp_path / "strategy.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.executescript("""
            CREATE TABLE v093_trades(trade_id TEXT,opened_at_ms INTEGER);
            CREATE TABLE v093_trade_events(trade_id TEXT,event_type TEXT,timestamp_ms INTEGER,
                                          price REAL,pnl REAL);
        """)
    script = """
import os, signal, sys, time
from types import SimpleNamespace
from observation_transaction import ObservationTransaction
tx = ObservationTransaction(SimpleNamespace(DB_PATH=sys.argv[1]))
assert tx.initialize(None) == (0, None)
now = time.time_ns()
tx.begin({"sequence": 1, "observation": {
    "kind": "tick", "symbol": "BTC-SWAP-USDT", "price": 100,
    "timestamp": now//1_000_000 - 2,
    "received_ns": now-1_000_000, "journal_admission_ns": now-1000}}, now, (0, None))
with tx.connect() as db:
    db.execute("INSERT INTO v093_trades VALUES('t',1)")
    db.execute("INSERT INTO v093_trade_events VALUES('t','TP1',1,102,2)")
    db.execute("INSERT INTO v093_trade_events VALUES('t','STOP_LOSS',1,99,-1)")
if sys.argv[2] == "True":
    tx.finish(1, "digest", {})
os.kill(os.getpid(), signal.SIGKILL)
"""
    result = subprocess.run([sys.executable, "-c", script, str(db_path), str(committed)], cwd=HERE,
                            env={**os.environ, "MCORE_PAPER_PROFILE": "main"})
    assert result.returncode == -signal.SIGKILL
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM v093_trades").fetchone()[0] == int(committed)
        assert db.execute("SELECT sequence,digest FROM observation_progress").fetchall() == (
            [(1, "digest")] if committed else []
        )
        events = db.execute("SELECT execution FROM paper_execution_latency ORDER BY id").fetchall()
        assert events == ([("Entry",), ("TP",), ("SL",)] if committed else [])
        assert db.execute("SELECT symbol,price,sequence FROM main_market_prices").fetchall() == (
            [("BTC-SWAP-USDT", 100, 1)] if committed else []
        )
        assert db.execute("SELECT COUNT(*) FROM paper_execution_commits").fetchone()[0] == int(committed)
    assert summarize([None, 2, 5]) == {"samples": 2, "p95": 5, "max": 5}


def test_entry_revision_archives_pending_once_without_deleting_history(tmp_path):
    from entry_v097 import prepare

    with sqlite3.connect(tmp_path / "entry.sqlite") as db:
        db.executescript("""
            CREATE TABLE ob_setups(ob_id TEXT PRIMARY KEY,status TEXT,score REAL);
            CREATE TABLE v093_setup_events(ob_id TEXT,event_type TEXT,timestamp_ms INTEGER,details_json TEXT);
            INSERT INTO ob_setups VALUES('pending','WAITING_1M_RETEST',81),('active','ACTIVE',92),
                                       ('closed','CLOSED',74);
            INSERT INTO v093_setup_events VALUES('pending','OB_CREATED',1000,'{}');
        """)
        db.execute("BEGIN")
        prepare(db, 2000)
        prepare(db, 3000)
        assert db.execute("SELECT ob_id,status,score FROM ob_setups ORDER BY ob_id").fetchall() == [
            ("active", "ACTIVE", 92), ("closed", "CLOSED", 74), ("pending", "STRATEGY_REPLACED", 81)]
        assert db.execute("SELECT event_type,timestamp_ms FROM v093_setup_events ORDER BY rowid").fetchall() == [
            ("OB_CREATED", 1000), ("STRATEGY_REPLACED", 2000)]


def test_entry_body_math_and_outward_tick_rounding():
    from decimal import Decimal
    from entry_v097 import body_lengths, swing_stop

    assert body_lengths("LONG", 99.7, 100.3, 100) == (Decimal("0.3"), Decimal("0.6"))
    assert body_lengths("SHORT", 100.3, 99.7, 100) == (Decimal("0.3"), Decimal("0.6"))
    assert body_lengths("LONG", 101, 101, 100) == (0, 0)
    assert swing_stop("LONG", 98, "0.1") == 97.9
    assert swing_stop("SHORT", 102, "0.1") == 102.1


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
@pytest.mark.parametrize("outcome", ["entry", "stop", "expiry"])
@pytest.mark.parametrize("five_inside", [False, True])
def test_v097_entry_sequence_in_every_profile(tmp_path, comparison, direction, outcome, five_inside):
    symbol = "PARITY-SWAP-USDT"
    start = 90_000_000
    confirmation = start + 600_000
    edge = 100
    sign = 1 if direction == "LONG" else -1

    def mirror(value):
        return edge + sign * (value - edge)

    def price(value, at):
        return {**tick(mirror(value), at), "symbol": symbol, "observed": at + 1}

    def candle(at, opening, close, *, low=None, high=None):
        low = min(opening, close) - 1.5 if low is None else low
        high = max(opening, close) + 1.5 if high is None else high
        low, high = sorted((mirror(low), mirror(high)))
        return [at, mirror(opening), high, low, mirror(close), 2, 0, 200, 3]

    def market(interval, *rows):
        return {"kind": "candles", "series": [[symbol, interval, rows]]}

    def clock(at):
        return {"kind": "clock", "timestamp": at}

    contracts = {"kind": "contracts", "contracts": [{"symbol": symbol, "price_tick": "0.1"}]}
    deliver(tmp_path, comparison, [contracts])
    db_paths = {
        variant: root / "data" / ("mcore-v0962.db" if variant == "lab-c" else "paper-b.sqlite3")
        for variant, root in comparison.items()
    }
    for variant, path in db_paths.items():
        with sqlite3.connect(path) as db:
            db.execute("""INSERT INTO ob_setups(
                ob_id,symbol,direction,ob_high,ob_low,entry,score,score_json,
                created_at_ms,bos_swing_price,status,direction_score,expires_at_ms
            ) VALUES('parity',?,?,?,?,?,90,'{}',?,100,'WAITING_5M_CONFIRMATION',90,?)""",
                       (symbol, direction, max(edge, mirror(95)), min(edge, mirror(95)),
                        mirror(97), start, start + 14_400_000))
            if variant == "main":
                evidence = {"v0963_filter_evidence": {"rsi_divergence": {
                    "interval_breakdown": {"5m": {"components": {"momentum": {f"{direction.lower()}_strength": 1.0}}}}
                }}}
                db.execute("""UPDATE ob_setups SET strategy_revision='v0965', direction_score_json=?
                              WHERE ob_id='parity'""", (json.dumps(evidence),))

    def verify(expected, *, fill=None):
        for variant, path in db_paths.items():
            with sqlite3.connect(path) as db:
                state = db.execute("""SELECT status,five_min_confirmed_at_ms,breakout_close_ms,touch_count
                                      FROM ob_setups WHERE ob_id='parity'""").fetchone()
                assert state == expected, variant
                trades = db.execute("SELECT entry_price,opened_at_ms,initial_stop FROM v093_trades").fetchall()
                if fill is None:
                    assert trades == [], variant
                else:
                    ((reference, opened, stop),) = trades
                    assert (reference, opened, stop) == (edge, fill, 91.9 if sign > 0 else 108.1), variant
                    targets, = db.execute("SELECT targets_json FROM v093_trades").fetchone()
                    fee = 0.0008
                    risk = abs(reference - stop) + fee * (reference + stop)
                    rewards = [sign * (target - reference) - fee * (target + reference)
                               for target in json.loads(targets)]
                    assert rewards == pytest.approx([risk * rr for rr in (1.4, 1.8, 2.2, 2.6)]), variant
                    details = db.execute("""SELECT details_json FROM v093_setup_events
                                           WHERE ob_id='parity' AND event_type='TRADE_ACTIVATED'""").fetchone()
                    audit = json.loads(details[0])
                    assert audit["trigger_tick_price"] == edge, variant
                    assert audit["entry_reference"] == edge and audit["trigger_tick_ms"] == fill, variant

    histories = []
    for interval, duration, count in (("5m", 300_000, 50), ("15m", 900_000, 50), ("1m", 60_000, 15)):
        end = confirmation // duration * duration
        rows = [candle(at, 97, 97) for at in range(end - count * duration, end, duration)]
        if interval == "5m":
            rows[-2] = candle(start, 104, 104)
            rows[-1] = (candle(start + duration, 104, 99) if five_inside
                        else candle(start + duration, 104, 104, low=100))
        if interval == "1m":
            rows[-5] = candle(confirmation - 5 * duration, 97, 97, low=92)
            rows[-1] = candle(confirmation - duration, 100, 103)
        histories.append(market(interval, *rows))
    # Keep the last 5m candle out of the journal until its simulated close.
    five = histories[0]["series"][0][2]
    deliver(tmp_path, comparison, [market("5m", *five[:-1]), *histories[1:], clock(confirmation - 1)])
    verify(("WAITING_5M_CONFIRMATION", None, None, 0))
    deliver(tmp_path, comparison, [market("5m", five[-1]), clock(confirmation), price(98, confirmation + 1)])
    verify(("WAITING_1M_RETEST", confirmation, None, 0))

    first_open = confirmation
    if not five_inside:
        rejected = candle(confirmation, 100, 103)
        inside = candle(confirmation + 60_000, 99, 99)
        first_open += 120_000
        deliver(tmp_path, comparison, [market("1m", rejected), price(100, confirmation + 60_001)])
        verify(("WAITING_1M_RETEST", confirmation, None, 0))
        deliver(tmp_path, comparison, [market("1m", inside), price(100, first_open + 1)])
        verify(("WAITING_1M_RETEST", confirmation, None, 0))

    # The first eligible candle contributes 1/4 and the second 2/2.
    # Duplicated and delivered-out-of-order observations contribute only once.
    first = candle(first_open, 97, 101)
    second = candle(first_open + 60_000, 100, 102)
    breakout = first_open + 120_000
    deliver(tmp_path, comparison, [market("1m", second), price(98, breakout + 1)])
    verify(("WAITING_1M_RETEST", confirmation, None, 0))
    deliver(tmp_path, comparison, [market("1m", first), market("1m", first), price(102, breakout + 2)])
    verify(("WAITING_1M_RETEST", confirmation, breakout, 0))
    for variant, path in db_paths.items():
        with sqlite3.connect(path) as db:
            details = json.loads(db.execute("""SELECT details_json FROM v093_setup_events
                WHERE event_type='1M_BREAKOUT_CONFIRMED' AND ob_id='parity'""").fetchone()[0])
            assert float(details["aggregate_outside"]) == 3, variant
            assert float(details["aggregate_total"]) == 6, variant

    if outcome == "entry":
        deliver(tmp_path, comparison, [price(100, breakout + 3), price(100, breakout + 3)])
        verify(("ACTIVE", confirmation, breakout, 1), fill=breakout + 3)
        deliver(tmp_path, comparison, [price(97, breakout + 4), price(96, breakout + 5)])
        for variant, path in db_paths.items():
            with sqlite3.connect(path) as db:
                closed, remaining, net = db.execute(
                    "SELECT closed_at_ms,remaining_quantity,realized_pnl FROM v093_trades").fetchone()
                assert closed == breakout + 4 and remaining == 0 and net < -12.5, variant
                assert db.execute("SELECT event_type FROM v093_trade_events WHERE pnl IS NOT NULL").fetchall() == [
                    ("HARD_LOSS",)], variant
    elif outcome == "stop":
        deliver(tmp_path, comparison, [price(91, breakout + 3)])
        verify(("INVALIDATED", confirmation, breakout, 0))
    else:
        expires = start + 14_400_000
        deliver(tmp_path, comparison, [price(100, expires), clock(expires)])
        verify(("EXPIRED", confirmation, breakout, 0))
