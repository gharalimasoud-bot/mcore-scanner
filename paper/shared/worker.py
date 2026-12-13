"""Consume the comparison feed through each variant's native strategy functions."""
import asyncio
import fcntl
import hashlib
import json
import os
import sqlite3
import subprocess
import time
from contextlib import ExitStack, contextmanager, nullcontext
import sys
from pathlib import Path

from entry_v097 import EntryRules, prepare
from observation_transaction import ObservationTransaction, read_legacy


async def run(variant, root):
    os.environ["MCORE_PAPER_SHARED_ENTRY"] = "1"
    if variant != "main" and os.environ.get("MCORE_PRIORITIZE_MAIN") == "1":
        if os.environ.get("MCORE_RESERVE_MAIN_CPU") == "1" and hasattr(os, "sched_getaffinity"):
            cpus = sorted(os.sched_getaffinity(0))
            if len(cpus) > 1:
                os.sched_setaffinity(0, cpus[1:])
        os.nice(5)
        subprocess.run(["/usr/bin/ionice", "-c", "2", "-n", "5", "-p", str(os.getpid())],
                       check=True)
    # Cutover holds this lock while replacing one paper account. The
    # dispatcher can continue serving all other profiles and the journal.
    if variant in ("main", "lab-c"):
        gate = root / ".paper-cutover.lock"
        if gate.is_file():
            with gate.open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH)
    ledger_engine = (root / "SOURCE_COMMIT").is_file()
    os.environ["MCORE_PAPER_PROFILE"] = variant
    sys.path.insert(0, str(root))
    from app.core import database
    # Install before strategy modules bind get_db. Initialization still uses
    # their original connection and schema migration path.
    original_connect = database.get_db
    transaction = None

    @contextmanager
    def observation_db():
        with (transaction.connect() if transaction else original_connect()) as db:
            yield db

    database.get_db = observation_db
    from app.market import candle_cache
    from app.market.candles import parse_candle
    from app.market.data_engine import DataEngine
    from app.signals.evaluation_repository import init_evaluation_table
    from app.trading import v093_service as strategy

    database.init_db()
    init_evaluation_table()
    strategy.init_v093_schema()
    if ledger_engine:
        from app.trading import v0962_ledger
        from app.trading.structural_stop import update_price_ticks
        from app.exchange.stablecoins import remember_venue_stablecoins
        from app.market.live_cache import update_ticker
        v0962_ledger.init_v0962_accounting_schema()
        assert v0962_ledger.get_active_strategy_revision() == "v0965"
        strategy.initialize_execution_symbols()
    else:
        from app.watchlist.service import get_watchlist
        update_price_ticks = strategy.update_price_ticks
    with original_connect() as db:
        db.execute("BEGIN IMMEDIATE")
        prepare(db, time.time_ns() // 1_000_000)
    if ledger_engine:
        def activate(setup, timestamp, _price):
            return strategy._activate_setup(setup, timestamp)
    else:
        activate = strategy._activate_setup
    entry = EntryRules(database.get_db, strategy, activate)
    engine = DataEngine()
    transaction = ObservationTransaction(database)
    transaction.original_connect = original_connect
    legacy = read_legacy(root)
    sequence, digest = transaction.initialize(legacy)
    state = transaction.state()
    last_ticks = {key[5:]: value for key, value in state.items() if key.startswith("tick:")}
    deferred = state.get("deferred", {})
    engine.contracts = state.get("contracts", [])
    engine.evaluation_attempted = state.get("evaluation_attempted", {})
    venue_contracts = state.get("venue_contracts", [])
    update_price_ticks(engine.contracts)
    entry.contracts(engine.contracts)
    if ledger_engine and engine.contracts:
        remember_venue_stablecoins(venue_contracts)

    writer = nullcontext
    if hasattr(strategy, "_trade_writer"):
        # Take the same lock as HTTP manual closes before the SQLite writer
        # reservation. Internal strategy calls already hold it for this event.
        writer = strategy._trade_writer
        strategy._trade_writer = nullcontext

    mirror_db = sqlite3.connect(root / "data" / "feed-progress.sqlite3", timeout=30)
    mirror_db.execute("PRAGMA journal_mode=WAL")
    mirror_db.execute("PRAGMA synchronous=FULL")

    def mirror(sequence, digest):
        if sequence:
            with mirror_db:
                mirror_db.execute("INSERT OR REPLACE INTO progress VALUES(1,?,?)", (sequence, digest))

    if legacy != (sequence, digest):
        mirror(sequence, digest)
    print(json.dumps({"variant": variant, "sequence": sequence, "digest": digest,
                      "database": str(database.DB_PATH.resolve())}), flush=True)

    batch_lock = ExitStack()
    last_mirror = time.monotonic()
    try:
        for line in sys.stdin.buffer:
            started_ns = time.time_ns()
            envelope = json.loads(line)
            if envelope["sequence"] != sequence + 1:
                raise RuntimeError(f"{variant}: missing or duplicate shared sequence")
            event = envelope["observation"]
            observation_key = b',"observation":'
            start = line.index(observation_key) + len(observation_key)
            end = line.rindex(b',"sequence":')
            expected = hashlib.sha256((digest or "").encode() + line[start:end]).hexdigest()
            if expected != envelope["digest"]:
                raise RuntimeError(f"{variant}: invalid observation digest")
            if not transaction.db.in_transaction:
                batch_lock.enter_context(writer())
            transaction.begin(envelope, started_ns, (sequence, digest))
            kind = event["kind"]
            if kind == "contracts":
                engine.contracts = event["contracts"]
                venue_contracts = event.get("venue_contracts", [])
                update_price_ticks(engine.contracts)
                entry.contracts(engine.contracts)
                if ledger_engine:
                    remember_venue_stablecoins(event.get("venue_contracts", []))
            elif kind == "candles":
                for symbol, interval, rows in event["series"]:
                    candle_cache.save_candles(symbol, interval, [parse_candle(row) for row in rows])
                    if interval == "1m":
                        entry.candles_changed(symbol)
                    elif interval == "5m" and rows:
                        entry.advance_5m(int(rows[-1][0]) + 300_000, symbol)
            elif kind == "clock":
                clock_start = time.monotonic_ns()
                now = event["timestamp"]
                symbols = [item["symbol"] for item in engine.contracts]
                if not ledger_engine:
                    await engine.evaluate_due_symbols(now)
                    symbols = get_watchlist(symbols_only=True)
                else:
                    await engine.evaluate_due_symbols(now, symbols=symbols)
                    strategy.record_v0962_allocation_if_changed(now)
                evaluation_done = time.monotonic_ns()
                strategy.initialize_live_cursors(symbols, now)
                strategy.process_new_5m_bos(symbols, now)
                entry.advance_5m(now)
                transaction.refresh_entry_symbols()
                transaction.refresh_active_trade_symbols()
                five_minute_done = time.monotonic_ns()
                if ledger_engine:
                    cutoffs = {symbol: pending[0][1] for symbol, pending in deferred.items()}
                    strategy.process_new_1m_candles(symbols, now, tick_cutoffs=cutoffs)
                    for symbol, pending in list(deferred.items()):
                        waiting = []
                        for price, timestamp in pending:
                            if now - timestamp <= 10_000 and (waiting or
                                    strategy.process_trade_price_tick(symbol, price, timestamp, defer_on_gap=True) is None):
                                waiting.append((price, timestamp))
                        if waiting:
                            deferred[symbol] = waiting
                        else:
                            del deferred[symbol]
                    cutoffs = {symbol: pending[0][1] for symbol, pending in deferred.items()}
                    strategy.process_new_1m_candles(symbols, now, tick_cutoffs=cutoffs)
                else:
                    strategy.process_new_1m_candles(symbols, now)
                if variant != "main" or os.environ.get("MCORE_HOURLY_EQUITY") != "1":
                    strategy.record_equity_snapshot(now)
                clock_done = time.monotonic_ns()
                if variant == "main" and clock_done - clock_start >= 50_000_000:
                    print("Main slow clock", envelope["sequence"],
                          "evaluation/watchlist,5m,1m/equity_ms",
                          *(round((end - start) / 1e6, 2) for start, end in zip(
                              (clock_start, evaluation_done, five_minute_done),
                              (evaluation_done, five_minute_done, clock_done))),
                          file=sys.stderr, flush=True)
            elif kind == "tick":
                symbol, price, timestamp = event["symbol"], event["price"], event["timestamp"]
                if not ledger_engine:
                    strategy.observe_market_tick(symbol, price, timestamp)
                else:
                    last_ticks[symbol] = (price, timestamp)
                    update_ticker(symbol, last_price=price, event_time_ms=timestamp,
                                  updated_at_ms=event["observed"])
                if symbol in transaction.entry_symbols:
                    entry.tick(symbol, price, timestamp)
                if symbol in transaction.active_trade_symbols:
                    strategy.process_corrective_price_tick(symbol, price, timestamp)
                if ledger_engine:
                    if strategy.execution_symbol_is_relevant(symbol):
                        if symbol in deferred:
                            strategy.process_deferred_trade_emergency(symbol, price, timestamp)
                            deferred[symbol].append((price, timestamp))
                        elif strategy.process_trade_price_tick(symbol, price, timestamp, defer_on_gap=True) is None:
                            deferred[symbol] = [(price, timestamp)]
            else:
                raise ValueError(f"Unknown market observation {kind}")
            sequence, digest = envelope["sequence"], envelope["digest"]
            updates = {}
            if kind == "contracts":
                updates = {"contracts": engine.contracts, "venue_contracts": venue_contracts}
            elif kind == "clock":
                updates["evaluation_attempted"] = engine.evaluation_attempted
                if ledger_engine:
                    updates["deferred"] = deferred
            elif ledger_engine and kind == "tick":
                updates["tick:" + symbol] = last_ticks[symbol]
                updates["deferred"] = deferred
            more = envelope.get("batch_more", False)
            transaction.finish(sequence, digest, updates, commit=not more)
            if more:
                continue
            batch_lock.close()
            clock = time.monotonic()
            if envelope.get("mirror_tail") or clock - last_mirror >= 0.020:
                mirror(sequence, digest)
                last_mirror = clock
            print(json.dumps({"sequence": sequence, "digest": digest}), flush=True)
    finally:
        transaction.db.close()
        batch_lock.close()
        mirror_db.close()
        await engine.close()


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1], Path(sys.argv[2]).resolve()))
