import json

from app.core.database import get_db
from app.signals.scoring import SCORING_VERSION, score_evaluation


def init_evaluation_table():
    with get_db() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS signal_evaluations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                analyzed_at INTEGER NOT NULL,
                source_timestamp INTEGER NOT NULL DEFAULT 0,
                btc_bias TEXT NOT NULL,
                decision TEXT NOT NULL,
                long_score REAL,
                short_score REAL,
                coverage_percent REAL NOT NULL,
                scoring_version TEXT,
                evidence_json TEXT NOT NULL,
                long_breakdown_json TEXT NOT NULL,
                short_breakdown_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(symbol, analyzed_at)
            )
        """)

        columns = {
            row["name"]
            for row in db.execute(
                "PRAGMA table_info(signal_evaluations)"
            ).fetchall()
        }
        if "source_timestamp" not in columns:
            db.execute("""
                ALTER TABLE signal_evaluations
                ADD COLUMN source_timestamp INTEGER NOT NULL DEFAULT 0
            """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_evaluations_symbol_time
            ON signal_evaluations(symbol, analyzed_at DESC)
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_evaluations_decision
            ON signal_evaluations(decision, analyzed_at DESC)
        """)


def get_due_evaluation_symbols(symbols, attempted=None, server_time=None):
    if not symbols:
        return []

    if not isinstance(server_time, int) or server_time <= 0:
        raise ValueError("server_time must be a positive integer")

    attempted = attempted or {}
    init_evaluation_table()
    placeholders = ",".join("?" for _ in symbols)

    duration_15m = 900_000
    latest_closed = (
        (server_time // duration_15m) * duration_15m
    ) - duration_15m

    with get_db() as db:
        rows = db.execute(f"""
            SELECT c.symbol, MAX(c.timestamp) AS source_timestamp
            FROM candles c
            WHERE c.interval = '15m'
              AND c.timestamp <= ?
              AND c.symbol IN ({placeholders})
            GROUP BY c.symbol
            HAVING MAX(c.timestamp) > COALESCE(
                (
                    SELECT MAX(e.source_timestamp)
                    FROM signal_evaluations e
                    WHERE e.symbol = c.symbol
                ), 0
            )
            ORDER BY source_timestamp ASC, c.symbol ASC
        """, [latest_closed, *symbols]).fetchall()

    return [
        (row["symbol"], row["source_timestamp"])
        for row in rows
        if attempted.get(row["symbol"]) != row["source_timestamp"]
    ]


def save_evaluation(symbol, analyzed_at, result, source_timestamp=None):
    if not isinstance(symbol, str) or not symbol:
        raise ValueError("Invalid symbol")
    if not isinstance(analyzed_at, int) or analyzed_at <= 0:
        raise ValueError("Invalid analyzed_at")
    if not isinstance(result, dict) or result.get("status") != "EVALUATED":
        raise ValueError("Only evaluated results can be saved")

    for key in ("long", "short", "evidence"):
        if key not in result:
            raise ValueError("Incomplete evaluation result")

    if source_timestamp is None:
        source_timestamp = analyzed_at

    init_evaluation_table()

    with get_db() as db:
        db.execute("""
            INSERT INTO signal_evaluations (
                symbol, analyzed_at, source_timestamp, btc_bias, decision,
                long_score, short_score, coverage_percent, scoring_version,
                evidence_json, long_breakdown_json, short_breakdown_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, analyzed_at) DO UPDATE SET
                source_timestamp=excluded.source_timestamp,
                btc_bias=excluded.btc_bias,
                decision=excluded.decision,
                long_score=excluded.long_score,
                short_score=excluded.short_score,
                coverage_percent=excluded.coverage_percent,
                scoring_version=excluded.scoring_version,
                evidence_json=excluded.evidence_json,
                long_breakdown_json=excluded.long_breakdown_json,
                short_breakdown_json=excluded.short_breakdown_json
        """, (
            symbol, analyzed_at, source_timestamp,
            result.get("btc_bias", "MIXED"),
            result.get("decision", "NOT_DECIDED"),
            result["long"].get("score"),
            result["short"].get("score"),
            result.get("coverage_percent", 0),
            result.get("scoring_version"),
            json.dumps(result["evidence"], ensure_ascii=False),
            json.dumps(result["long"].get("breakdown", {}), ensure_ascii=False),
            json.dumps(result["short"].get("breakdown", {}), ensure_ascii=False),
        ))



def get_evaluation_for_source(symbol, source_timestamp):
    if not isinstance(symbol, str) or not symbol:
        raise ValueError("Invalid symbol")
    if not isinstance(source_timestamp, int) or source_timestamp < 0:
        raise ValueError("Invalid source_timestamp")

    init_evaluation_table()

    with get_db() as db:
        row = db.execute("""
            SELECT symbol, analyzed_at, source_timestamp, decision, scoring_version, btc_bias,
                   long_score, short_score, long_breakdown_json, short_breakdown_json, evidence_json
            FROM signal_evaluations
            WHERE symbol = ? AND source_timestamp = ?
            ORDER BY analyzed_at DESC
            LIMIT 1
        """, (symbol, source_timestamp)).fetchone()

    if not row:
        return None
    result = dict(row)
    for key in ("long_breakdown_json", "short_breakdown_json", "evidence_json"):
        try:
            result[key.removesuffix("_json")] = json.loads(result.pop(key) or "{}")
        except (TypeError, ValueError):
            result[key.removesuffix("_json")] = {}
    if result["scoring_version"] != SCORING_VERSION:
        try:
            scores = score_evaluation(result["evidence"], btc_bias=result["btc_bias"])
        except ValueError:
            return None
        for direction in ("long", "short"):
            result[f"{direction}_score"] = scores[direction]["score"]
            result[f"{direction}_breakdown"] = scores[direction]["breakdown"]
    return result

def get_recent_evaluations(symbol=None, limit=100):
    if not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")

    init_evaluation_table()
    query = "SELECT * FROM signal_evaluations"
    params = []

    if symbol:
        query += " WHERE symbol = ?"
        params.append(symbol)

    query += " ORDER BY analyzed_at DESC LIMIT ?"
    params.append(limit)

    with get_db() as db:
        cursor = db.execute(query, params)
        columns = [item[0] for item in cursor.description]
        rows = cursor.fetchall()

    return [dict(zip(columns, row)) for row in rows]
