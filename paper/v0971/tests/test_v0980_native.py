"""Contract checks for the native migration, not proof of an integrated engine."""
from app.strategy.ob_hybrid import build_hourly_ob

def test_missing_hourly_history_cannot_create_setup():
    assert build_hourly_ob("BTC-SWAP-USDT", candles_1h=[],
                           candles_15m=[], candles_4h=[]) is None
