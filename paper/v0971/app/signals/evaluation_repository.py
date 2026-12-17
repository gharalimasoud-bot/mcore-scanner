"""Process-local evaluations keyed by the exact closed 15m source candle."""

from collections import OrderedDict
from copy import deepcopy
from itertools import islice
from threading import Lock
import time

from app.core.database import get_db
from app.market.candles import INTERVAL_MS
from app.signals.market_analyzer import analyze_symbol
from app.strategy.native_mode import SOURCE_TF, TTL_MS

SIGNAL_TTL_MS = TTL_MS
SOURCE_INTERVAL_MS = INTERVAL_MS[SOURCE_TF]
MAX_EVALUATIONS = 8192
_cache = OrderedDict()
_lock = Lock()


def get_due_evaluation_symbols(symbols, attempted=None, server_time=None):
    if not symbols:
        return []
    if not isinstance(server_time, int) or server_time <= 0:
        raise ValueError("server_time must be a positive integer")

    attempted = attempted or {}
    latest_closed = (server_time // SOURCE_INTERVAL_MS - 1) * SOURCE_INTERVAL_MS
    import json
    with get_db() as db:
        rows = db.execute("""
            WITH requested AS (SELECT DISTINCT value AS symbol FROM json_each(?))
            SELECT symbol, (SELECT timestamp FROM candles
                WHERE candles.symbol=requested.symbol AND interval=?
                  AND timestamp BETWEEN ? AND ?
                ORDER BY timestamp DESC LIMIT 1) AS source_timestamp
            FROM requested WHERE source_timestamp IS NOT NULL
            ORDER BY source_timestamp,symbol
        """, (json.dumps(symbols),SOURCE_TF,server_time-SIGNAL_TTL_MS-SOURCE_INTERVAL_MS+1,
              latest_closed)).fetchall()

    return [(row["symbol"], row["source_timestamp"]) for row in rows
            if attempted.get(row["symbol"]) != row["source_timestamp"]]


def get_evaluation_for_source(symbol, source_timestamp):
    if not isinstance(symbol, str) or not symbol:
        raise ValueError("Invalid symbol")
    if not isinstance(source_timestamp, int) or source_timestamp < 0:
        raise ValueError("Invalid source_timestamp")

    cached = cached_evaluation(symbol,source_timestamp)
    if cached is not None:
        return cached
    return publish_evaluation(symbol,source_timestamp,compute_evaluation(symbol,source_timestamp))


def cached_evaluation(symbol,source_timestamp):
    key=symbol,source_timestamp
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return deepcopy(_cache[key])
    return None


def compute_evaluation(symbol,source_timestamp,db_path=None):
    """Pure evaluation, callable in a spawned worker; no ledger writes."""
    if db_path is not None:
        from pathlib import Path
        from app.core import database
        database.DB_PATH=Path(db_path)
    # The source open determines the as-of time for every timeframe and BTC.
    # A scheduler delay or restart must not introduce subsequent candles.
    close_time = source_timestamp + SOURCE_INTERVAL_MS
    result = analyze_symbol(symbol, close_time)
    if result.get("status") != "EVALUATED" or result.get("source_timestamp") != source_timestamp:
        return None

    evaluation = {
        "symbol": symbol,
        "analyzed_at": close_time,
        "source_timestamp": source_timestamp,
        "btc_bias": result["btc_bias"],
        "decision": result["decision"],
        "coverage_percent": result["coverage_percent"],
        "scoring_version": result["scoring_version"],
        "evidence": result["evidence"],
        "target_profile": result.get("target_profile"),
    }
    for direction in ("long", "short"):
        evaluation[f"{direction}_score"] = result[direction].get("score")
        evaluation[f"{direction}_breakdown"] = result[direction].get("breakdown", {})

    return evaluation


def publish_evaluation(symbol,source_timestamp,evaluation):
    """Share the exact same first successful result with execution and UI."""
    if evaluation is None:
        return None
    if evaluation.get("symbol")!=symbol or evaluation.get("source_timestamp")!=source_timestamp:
        raise ValueError("Evaluation source mismatch")
    key=symbol,source_timestamp
    with _lock:
        evaluation = _cache.setdefault(key, evaluation)
        _cache.move_to_end(key)
        if len(_cache) > MAX_EVALUATIONS:
            _cache.popitem(last=False)
        return deepcopy(evaluation)


def _recent_rows():
    cutoff = time.time_ns() // 1_000_000 - SIGNAL_TTL_MS
    with _lock:
        return sorted(
            (item for item in _cache.values() if item["analyzed_at"] > cutoff),
            key=lambda item: (-item["analyzed_at"], item["symbol"]),
        )


def get_recent_evaluations(symbol=None, limit=100):
    if not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    rows = (item for item in _recent_rows() if not symbol or item["symbol"] == symbol)
    return deepcopy(list(islice(rows, limit)))


def get_latest_evaluations():
    latest = {}
    for item in _recent_rows():
        latest.setdefault(item["symbol"], item)
    return deepcopy(list(latest.values()))


def evaluation_counts():
    rows = _recent_rows()
    return len(rows), len({item["symbol"] for item in rows})
