from datetime import date, timedelta
from pathlib import Path
import sqlite3
import os
import time
import importlib.util
import shutil
import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory

spec = importlib.util.spec_from_file_location("retention", Path(__file__).with_name("retention.py"))
retention = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retention)


class RetentionTest(unittest.TestCase):
    def test_calendar_retention(self):
        today = date(2027, 1, 21)
        days = {today - timedelta(days=i) for i in range(150)}
        keep = retention.keep_dates(days)
        self.assertEqual(keep, {today - timedelta(days=i) for i in range(7)} |
                         {date(2027, 1, 10), date(2027, 1, 3), date(2026, 12, 31), date(2026, 11, 30)})
        self.assertEqual(retention.keep_dates({today}), {today})

    def test_alert_boundaries(self):
        with TemporaryDirectory() as folder, patch.object(retention, "STATE", Path(folder)), \
                patch.object(retention, "MAIN", Path(__file__)), patch.object(retention.shutil, "disk_usage") as disk, \
                patch.object(retention.syslog, "syslog"), patch.object(retention.subprocess, "run") as send:
            for used in [68, 70, 72, 80, 90, 92, 40]:
                disk.return_value.used = used
                disk.return_value.free = 100 - used
                retention.monitor(used)
            self.assertEqual(send.call_count, 3)

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which("lsof"), "run with server permissions")
    def test_trial_cleanup(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp) / "mcore-trial.abcdef"
            folder.mkdir(mode=0o700)
            trial = folder / "trial.db"
            db = sqlite3.connect(trial)
            db.execute("CREATE TABLE v093_trades(id INTEGER)")
            db.close()
            rollback = folder / "before.db"
            shutil.copyfile(trial, rollback)
            now = time.time()
            later = now + 3 * retention.DAY
            retention.clean_trials(now, Path(temp))
            self.assertTrue(trial.exists())
            with trial.open("rb"):
                retention.clean_trials(later, Path(temp))
                self.assertTrue(trial.exists())
            wal = folder / "trial.db-wal"
            wal.write_bytes(b"pending")
            retention.clean_trials(later, Path(temp))
            self.assertTrue(trial.exists())
            wal.write_bytes(b"")
            retention.clean_trials(later, Path(temp))
            self.assertFalse(trial.exists())
            self.assertTrue(rollback.exists())

    @unittest.skipUnless(shutil.which("zstd"), "requires zstd")
    def test_backup_restore_and_retry(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            main, retired = root / "main.db", root / "retired.sqlite3"
            for path in (main, retired):
                db = sqlite3.connect(path)
                for table in ("candles", "v093_trades", "v093_trade_events", "v093_equity_snapshots"):
                    db.execute(f"CREATE TABLE {table}(id INTEGER)")
                db.close()
            with patch.multiple(retention, ROOT=root, BACKUPS=root/"snapshots", MAIN=main, RETIRED=retired):
                retention.backup(date.today())
                retention.backup(date.today())
                self.assertEqual(len(list(retention.BACKUPS.iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
