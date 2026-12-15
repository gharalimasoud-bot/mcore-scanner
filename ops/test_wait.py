import sqlite3
import unittest
from storage_wait import patch

class TestWait(unittest.TestCase):
    def test_wait(self):
        src = b'db=sqlite3.connect(":memory:", uri=True, timeout=0)'
        scope = {"sqlite3":sqlite3}
        exec(patch(src),scope)
        db = scope["db"]
        self.assertEqual(db.execute("pragma busy_timeout").fetchone()[0],2000)
        db.close()
        for bad in [src+src,b""]:
            with self.assertRaises(ValueError):
                patch(bad)
