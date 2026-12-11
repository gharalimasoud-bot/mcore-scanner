import tempfile
import unittest
from pathlib import Path

from app.core import database
from app.market.candles import INTERVAL_MS
from app.market.candle_cache import update_candle_cache
from app.market.candle_repository import load_closed_candles


class FakeToobitAPI:
    def __init__(self, candles):
        self.candles = candles
        self.calls = []
        self.closed = False

    async def klines(
        self, symbol, interval="1m", limit=200,
        start_time=None, end_time=None
    ):
        self.calls.append({
            "start_time": start_time,
            "end_time": end_time,
            "limit": limit,
        })

        rows = [
            row for row in self.candles
            if (start_time is None or row[0] >= start_time)
            and (end_time is None or row[0] <= end_time)
        ]

        return rows[:limit]

    async def close(self):
        self.closed = True


class CandleHistoryBackfillTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db_path = database.DB_PATH
        database.DB_PATH = Path(self.temp.name) / "test.db"
        database.init_db()

    def tearDown(self):
        database.DB_PATH = self.old_db_path
        self.temp.cleanup()

    def make_rows(self, count, start=0):
        duration = INTERVAL_MS["1m"]
        return [
            [
                start + i * duration,
                "100", "101", "99", "100",
                "10", start + i * duration + duration - 1,
                "1000", "5",
            ]
            for i in range(count)
        ]

    async def test_initial_backfill_fetches_all_pages(self):
        duration = INTERVAL_MS["1m"]
        rows = self.make_rows(1205)
        server_time = 1206 * duration

        api = FakeToobitAPI(rows)

        result = await update_candle_cache(
            symbol="TEST-SWAP-USDT",
            interval="1m",
            initial_limit=200,
            api=api,
            server_time=server_time,
            initial_start_time=0,
        )

        candles = load_closed_candles(
            "TEST-SWAP-USDT",
            "1m",
            server_time,
            limit=1300,
        )

        self.assertEqual(len(candles), 1205)
        self.assertEqual(result["inserted"], 1205)
        self.assertEqual(result["pages"], 2)
        self.assertEqual(len(api.calls), 2)
        self.assertEqual(candles[0].timestamp, 0)
        self.assertEqual(candles[-1].timestamp, 1204 * duration)

        timestamps = [c.timestamp for c in candles]
        self.assertEqual(len(timestamps), len(set(timestamps)))
        self.assertEqual(
            [b - a for a, b in zip(timestamps, timestamps[1:])],
            [duration] * 1204,
        )

    async def test_initial_backfill_excludes_unclosed_candle(self):
        duration = INTERVAL_MS["1m"]
        rows = self.make_rows(3)
        api = FakeToobitAPI(rows)

        # Timestamp 2*duration is not yet closed at this server time.
        server_time = 3 * duration - 1

        result = await update_candle_cache(
            symbol="TEST2-SWAP-USDT",
            interval="1m",
            api=api,
            server_time=server_time,
            initial_start_time=0,
        )

        candles = load_closed_candles(
            "TEST2-SWAP-USDT", "1m", server_time, limit=10
        )

        self.assertEqual(len(candles), 2)
        self.assertEqual(result["inserted"], 2)
        self.assertEqual(
            [c.timestamp for c in candles],
            [0, duration],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
