"""Consume the comparison feed through each variant's native strategy functions."""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path


async def run(variant, root):
    if variant != "main" and os.environ.get("MCORE_PRIORITIZE_MAIN") == "1":
        os.nice(5)
        subprocess.run(["/usr/bin/ionice", "-c", "2", "-n", "5", "-p", str(os.getpid())],
                       check=True)
    if variant != "lab-c":
        os.environ["MCORE_PAPER_PROFILE"] = variant
    sys.path.insert(0, str(root))
    from app.core import database
    from app.market import candle_cache
    from app.market.candles import parse_candle
    from app.market.data_engine import DataEngine
    from app.signals.evaluation_repository import init_evaluation_table
    from app.trading import v093_service as strategy

    database.init_db()
    init_evaluation_table()
    strategy.init_v093_schema()
    if variant == "lab-c":
        from app.trading import v0962_ledger
        from app.trading.structural_stop import update_price_ticks
        from app.exchange.stablecoins import remember_venue_stablecoins
        from app.market.live_cache import update_ticker
        v0962_ledger.init_v0962_accounting_schema()
        assert v0962_ledger.get_active_strategy_revision() == "v0965"
        strategy.initialize_execution_symbols()
    else:
        from app.watchlist.service import get_watchlist
    engine = DataEngine()
    last_ticks = {}
    deferred = {}
    feed_db = sqlite3.connect(root / "data" / "feed-progress.sqlite3")
    feed_db.execute("""CREATE TABLE IF NOT EXISTS progress
                    (id INTEGER PRIMARY KEY CHECK(id=1), sequence INTEGER NOT NULL, digest TEXT NOT NULL)""")
    feed_db.commit()
    checkpoint = feed_db.execute("SELECT sequence,digest FROM progress").fetchone()
    sequence = checkpoint[0] if checkpoint else 0
    print(json.dumps({"variant": variant, "sequence": sequence, "digest": checkpoint[1] if checkpoint else None,
                      "database": str(database.DB_PATH.resolve())}), flush=True)

    try:
        for line in sys.stdin:
            envelope = json.loads(line)
            if envelope["sequence"] != sequence + 1:
                raise RuntimeError(f"{variant}: missing or duplicate shared sequence")
            event = envelope["observation"]
            kind = event["kind"]
            if kind == "contracts":
                engine.contracts = event["contracts"]
                if variant == "lab-c":
                    update_price_ticks(engine.contracts)
                    remember_venue_stablecoins(event.get("venue_contracts", []))
            elif kind == "candles":
                for symbol, interval, rows in event["series"]:
                    candle_cache.save_candles(symbol, interval, [parse_candle(row) for row in rows])
            elif kind == "clock":
                now = event["timestamp"]
                symbols = [item["symbol"] for item in engine.contracts]
                if variant != "lab-c":
                    await engine.evaluate_due_symbols(now)
                    symbols = [row["symbol"] for row in get_watchlist()]
                else:
                    await engine.evaluate_due_symbols(now, symbols=symbols)
                    strategy.record_v0962_allocation_if_changed(now)
                strategy.initialize_live_cursors(symbols, now)
                strategy.expire_unactivated_setups(now)
                strategy.process_new_5m_bos(symbols, now)
                strategy.process_new_5m_candles(symbols, now)
                if variant == "lab-c":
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
                strategy.record_equity_snapshot(now)
            elif kind == "tick":
                # B-derived engines use ticks for account marks and BTC allocation.
                # Their trade signals and exits still use closed candles.
                if variant != "lab-c":
                    strategy.observe_market_tick(event["symbol"], event["price"], event["timestamp"])
                if variant == "lab-c":
                    symbol, price, timestamp = event["symbol"], event["price"], event["timestamp"]
                    previous = last_ticks.get(symbol)
                    last_ticks[symbol] = (price, timestamp)
                    update_ticker(symbol, last_price=price, event_time_ms=timestamp,
                                  updated_at_ms=event["observed"])
                    if strategy.execution_symbol_is_relevant(symbol):
                        if previous is not None and timestamp - previous[1] <= 10_000:
                            strategy.process_retest_entry_tick(symbol, previous[0], price, timestamp)
                        else:
                            strategy.observe_live_retest_touch(symbol, price, timestamp)
                        if symbol in deferred:
                            strategy.process_deferred_trade_emergency(symbol, price, timestamp)
                            deferred[symbol].append((price, timestamp))
                        elif strategy.process_trade_price_tick(symbol, price, timestamp, defer_on_gap=True) is None:
                            deferred[symbol] = [(price, timestamp)]
            else:
                raise ValueError(f"Unknown market observation {kind}")
            sequence = envelope["sequence"]
            feed_db.execute("INSERT OR REPLACE INTO progress VALUES(1,?,?)", (sequence, envelope["digest"]))
            feed_db.commit()
            print(json.dumps({"sequence": sequence, "digest": envelope["digest"]}), flush=True)
    finally:
        feed_db.close()
        await engine.close()


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1], Path(sys.argv[2]).resolve()))
