from app.core.database import get_db
from app.market.candles import INTERVAL_MS

SYMBOL = "BTC-SWAP-USDT"

def run_health_check():
    print("\n========== M-CORE DATA HEALTH CHECK ==========\n")

    all_passed = True

    with get_db() as db:
        for interval, duration in INTERVAL_MS.items():
            rows = db.execute("""
                SELECT timestamp, open, high, low, close, volume
                FROM candles
                WHERE symbol = ? AND interval = ?
                ORDER BY timestamp
            """, (SYMBOL, interval)).fetchall()

            timestamps = [r["timestamp"] for r in rows]

            gaps = [
                (timestamps[i-1], timestamps[i])
                for i in range(1, len(timestamps))
                if timestamps[i] - timestamps[i-1] != duration
            ]

            invalid_ohlc = [
                r for r in rows
                if r["high"] < max(r["open"], r["close"], r["low"])
                or r["low"] > min(r["open"], r["close"], r["high"])
            ]

            invalid_values = [
                r for r in rows
                if any(
                    r[key] is None
                    for key in ("open", "high", "low", "close", "volume")
                )
                or r["volume"] < 0
            ]

            duplicate_count = db.execute("""
                SELECT COUNT(*) FROM (
                    SELECT timestamp
                    FROM candles
                    WHERE symbol = ? AND interval = ?
                    GROUP BY timestamp
                    HAVING COUNT(*) > 1
                )
            """, (SYMBOL, interval)).fetchone()[0]

            checks = {
                "minimum_200_candles": len(rows) >= 200,
                "no_time_gaps": len(gaps) == 0,
                "valid_ohlc": len(invalid_ohlc) == 0,
                "valid_values": len(invalid_values) == 0,
                "no_duplicates": duplicate_count == 0,
            }

            passed = all(checks.values())
            all_passed = all_passed and passed

            print(f"[{'PASS' if passed else 'FAIL'}] {interval}")
            print(f"  Candles: {len(rows)}")
            print(f"  Gaps: {len(gaps)}")
            print(f"  Invalid OHLC: {len(invalid_ohlc)}")
            print(f"  Invalid values: {len(invalid_values)}")
            print(f"  Duplicates: {duplicate_count}")

            for name, result in checks.items():
                print(f"  {'OK' if result else 'FAIL'}: {name}")

    print("\n==============================================")
    print("FINAL RESULT:", "ALL CHECKS PASSED" if all_passed else "ISSUES FOUND")
    print("==============================================\n")

if __name__ == "__main__":
    run_health_check()
