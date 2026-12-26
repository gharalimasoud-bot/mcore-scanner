import unittest,io,json
from unittest.mock import patch
import balance
class Tests(unittest.TestCase):
    def test_unknown(self):
        for value in (None,[],{'code':-1},[{}]):
            self.assertIn('failed',balance.classify(value))
    def test_live_zero(self):
        self.assertIn('No TBV',balance.classify([dict(coin='USDT',availableBalance='0')]))
    def test_mixed(self):
        self.assertIn('Mixed',balance.classify([dict(coin='USDT'),dict(coin='TBV_USDT')]))
    def test_demo_still_locked(self):
        self.assertIn('unverified',balance.classify([dict(coin='TBV_USDT',availableBalance='10000')]))
    @patch('balance.http.client.HTTPSConnection')
    @patch('balance.Path.exists',return_value=True)
    def test_kill(self,exists,conn):
        self.assertEqual('Disabled',balance.check())
        conn.assert_not_called()
    @patch('balance.http.client.HTTPSConnection')
    @patch('balance.Path.exists',return_value=False)
    @patch('balance.sys.stdin')
    def test_redirect(self,stdin,exists,conn):
        stdin.buffer=io.BytesIO(json.dumps(['fake','dummy']).encode())
        conn.return_value.getresponse.return_value.status=302
        self.assertIn('not verified',balance.check())
        conn.assert_called_once_with('api.toobit.com',timeout=10)
        req=conn.return_value.request
        req.assert_called_once()
        self.assertEqual(req.call_args.args[0],'GET')
        self.assertTrue(req.call_args.args[1].startswith('/api/v1/futures/balance?timestamp='))

import tempfile,sqlite3
from decimal import Decimal as D
import preflight as p
class Offline(unittest.TestCase):
    def test_budget(self):
        self.assertEqual(p.budget(p.START),(500,2500))
        self.assertEqual(p.budget(D(9000)),(450,2250))
    def test_synthetic_lots(self):
        self.assertEqual(p.contracts(p.START,D(49000),D('.001'),D('.1'),D(1),D(100)),D(51))
        with self.assertRaises(ValueError):
            p.contracts(p.START,D(49000),D('.001'),D('.1'),D(52),D(100))
    def test_no_allowed_markets(self):
        for s in ('BTC-SWAP-USDT','TBV_BTC-SWAP-USDT','TBV_BTC-SWAP-TBV_USDT'):
            with self.assertRaises(PermissionError):p.require_verified(s)
    @patch('preflight.require_verified',return_value=None)
    def test_offline_restart(self,stub):
        with tempfile.TemporaryDirectory() as tmp:
            db=sqlite3.connect(tmp+'/sim.db')
            p.stage_once(db,'fixture','SIM',D(1))
            db.close()
            db=sqlite3.connect(tmp+'/sim.db')
            self.assertEqual(db.execute('select count(*) from pending').fetchone()[0],1)
            with self.assertRaises(sqlite3.IntegrityError):p.stage_once(db,'fixture','SIM',D(1))
            db.close()
