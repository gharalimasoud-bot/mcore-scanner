import json

from app.core.database import get_db
from app.signals.evaluation_repository import get_latest_evaluations

THRESHOLD = 70.0


def _watchlist(query, limit, threshold):
    result = []
    for item in get_latest_evaluations():
        if query not in item["symbol"] or item["coverage_percent"] <= 0:
            continue
        long_score = item["long_score"] or 0
        short_score = item["short_score"] or 0
        item["best_direction"] = "LONG" if long_score >= short_score else "SHORT"
        item["best_score"] = max(long_score, short_score)
        if threshold is None or item["best_score"] >= threshold:
            result.append(item)

    result.sort(key=lambda item: (-item["best_score"], item["symbol"]))
    result = result[:limit]
    if not result:
        return result

    with get_db() as db:
        prices = {row["symbol"]: row for row in db.execute("""
            SELECT symbol.value AS symbol, candle.close, candle.timestamp
            FROM json_each(?) AS symbol
            LEFT JOIN candles AS candle ON candle.rowid=(
                SELECT rowid FROM candles
                WHERE symbol=symbol.value AND interval='1m'
                ORDER BY timestamp DESC LIMIT 1
            )
        """, (json.dumps([item["symbol"] for item in result]),))}
    for item in result:
        price = prices[item["symbol"]]
        item["current_price"] = price["close"]
        item["current_price_timestamp"] = price["timestamp"]
    return result


def get_watchlist(limit=600):
    return _watchlist("", limit, THRESHOLD)


def search_watchlist(query, limit=50):
    query = str(query or "").strip().upper()
    if not query:
        return []
    if not 1 <= int(limit) <= 100:
        raise ValueError("limit must be between 1 and 100")
    return _watchlist(query, int(limit), None)
