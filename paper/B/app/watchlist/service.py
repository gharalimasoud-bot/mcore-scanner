import json
from app.core.database import get_db

from app.trading.paper_profile import DIRECTION_MINIMUM as THRESHOLD


def get_watchlist(limit=600, *, symbols_only=False):
    fields = "e.symbol" if symbols_only else """
            e.*,
            (SELECT c.close FROM candles c WHERE c.symbol=e.symbol AND c.interval='1m'
             ORDER BY c.timestamp DESC LIMIT 1) AS current_price,
            (SELECT c.timestamp FROM candles c WHERE c.symbol=e.symbol AND c.interval='1m'
             ORDER BY c.timestamp DESC LIMIT 1) AS current_price_timestamp
    """
    with get_db() as db:
        rows = db.execute(f"""
            SELECT {fields}
            FROM signal_evaluations e
            JOIN (
                SELECT symbol, MAX(analyzed_at) AS latest
                FROM signal_evaluations GROUP BY symbol
            ) x ON x.symbol=e.symbol AND x.latest=e.analyzed_at
            WHERE e.coverage_percent > 0
              AND (e.long_score >= ? OR e.short_score >= ?)
            ORDER BY MAX(COALESCE(e.long_score,0),COALESCE(e.short_score,0)) DESC
            LIMIT ?
        """, (THRESHOLD, THRESHOLD, limit)).fetchall()
    if symbols_only:
        return [row["symbol"] for row in rows]
    result = []
    for r in rows:
        d = dict(r)
        d["best_direction"] = "LONG" if (d["long_score"] or 0) >= (d["short_score"] or 0) else "SHORT"
        d["best_score"] = max(d["long_score"] or 0, d["short_score"] or 0)
        if d.get("current_price") is not None:
            d["current_price"] = float(d["current_price"])
        if d.get("current_price_timestamp") is not None:
            d["current_price_timestamp"] = int(d["current_price_timestamp"])
        for field in ("evidence_json", "long_breakdown_json", "short_breakdown_json"):
            try:
                d[field.removesuffix("_json")] = json.loads(d.pop(field))
            except Exception:
                d[field.removesuffix("_json")] = {}
        result.append(d)
    return result


def search_watchlist(query, limit=50):
    """Search latest evaluated symbols without the Watchlist score threshold."""
    query = str(query or "").strip().upper()
    if not query:
        return []
    if not 1 <= int(limit) <= 100:
        raise ValueError("limit must be between 1 and 100")

    with get_db() as db:
        rows = db.execute("""
            WITH ranked AS (
                SELECT e.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY e.symbol
                           ORDER BY e.analyzed_at DESC, e.id DESC
                       ) AS row_num
                FROM signal_evaluations e
                WHERE e.symbol LIKE ?
                  AND e.coverage_percent > 0
            )
            SELECT r.*,
                   (SELECT c.close FROM candles c
                    WHERE c.symbol=r.symbol AND c.interval='1m'
                    ORDER BY c.timestamp DESC LIMIT 1) AS current_price,
                   (SELECT c.timestamp FROM candles c
                    WHERE c.symbol=r.symbol AND c.interval='1m'
                    ORDER BY c.timestamp DESC LIMIT 1) AS current_price_timestamp
            FROM ranked r
            WHERE r.row_num=1
            ORDER BY MAX(COALESCE(r.long_score,0),
                         COALESCE(r.short_score,0)) DESC,
                     r.symbol ASC
            LIMIT ?
        """, (f"%{query}%", int(limit))).fetchall()

    result = []
    for row in rows:
        item = dict(row)
        item.pop("row_num", None)
        long_score = item.get("long_score") or 0
        short_score = item.get("short_score") or 0
        item["best_direction"] = "LONG" if long_score >= short_score else "SHORT"
        item["best_score"] = max(long_score, short_score)
        if item.get("current_price") is not None:
            item["current_price"] = float(item["current_price"])
        if item.get("current_price_timestamp") is not None:
            item["current_price_timestamp"] = int(item["current_price_timestamp"])
        for field in ("evidence_json", "long_breakdown_json", "short_breakdown_json"):
            output_field = field.removesuffix("_json")
            try:
                item[output_field] = json.loads(item.pop(field))
            except (TypeError, ValueError):
                item[output_field] = {}
        result.append(item)
    return result
