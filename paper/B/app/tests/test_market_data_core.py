import unittest
from app.exchange.toobit import is_crypto_usdt_contract, filter_crypto_contracts
from app.market.data_engine import DataEngine

class MarketDataCoreTests(unittest.TestCase):
    def valid(self):
        return {"symbol":"BTC-SWAP-USDT","status":"TRADING","quoteAsset":"USDT",
                "marginToken":"USDT","inverse":False,"isRwa":False,"categories":["crypto"]}
    def test_only_trading_linear_crypto_usdt_swap_is_kept(self):
        valid=self.valid()
        invalid=dict(valid,symbol="BTC-USDT")
        forex=dict(valid,categories=["forex"])
        inactive=dict(valid,status="OFFLINE")
        self.assertTrue(is_crypto_usdt_contract(valid))
        self.assertFalse(is_crypto_usdt_contract(invalid))
        self.assertFalse(is_crypto_usdt_contract(forex))
        self.assertFalse(is_crypto_usdt_contract(inactive))
        self.assertEqual(filter_crypto_contracts({"contracts":[valid,invalid,forex,inactive]}),[valid])
    def test_gap_detector_reports_first_missing_candle(self):
        class C:
            def __init__(self,t):self.timestamp=t
        self.assertEqual(DataEngine._first_gap([C(120_000),C(180_000)],0,60_000),(60_000,120_000))
        self.assertIsNone(DataEngine._first_gap([C(60_000),C(120_000)],0,60_000))

if __name__=="__main__":unittest.main()
