import sqlite3

import pytest

from app.trading.paper_risk import admission_margin, btc_intervals, slot_allocation


@pytest.mark.parametrize(("five", "fifteen", "hour", "distance", "expected"), [
    (None, "BULLISH", "BULLISH", None, (5, 5)),
    ("BULLISH", "BULLISH", "BULLISH", -0.5, (8, 2)),
    ("BEARISH", "BEARISH", "BEARISH", 0, (3, 7)),
    ("BULLISH", None, "BULLISH", 0.5, (6, 4)),
    ("BULLISH", "BEARISH", "BEARISH", 0.5, (5, 5)),
    ("BEARISH", "BEARISH", "BULLISH", -0.5, (4, 6)),
    ("BULLISH", "BULLISH", "BULLISH", 0.01, (8, 2)),
    ("BEARISH", "BEARISH", "BEARISH", -4, (2, 8)),
    ("BEARISH", "BEARISH", "BEARISH", -0.00999, (3, 7)),
    ("BULLISH", "BULLISH", "BULLISH", 4.000001, (7, 3)),
])
def test_btc_slot_boundaries(five, fifteen, hour, distance, expected):
    intervals = {tf: {"status": "VALID" if direction else "MISSING", "direction": direction}
                 for tf, direction in zip(("5m", "15m", "1h"), (five, fifteen, hour), strict=True)}
    intervals["5m"]["distance_percent"] = distance
    allocation = slot_allocation(intervals)
    assert (allocation["long_slots"], allocation["short_slots"]) == expected


def test_btc_uses_fifty_contiguous_closed_candles():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE candles(symbol, interval, timestamp, close)")
    db.executemany("INSERT INTO candles VALUES('BTC-SWAP-USDT','5m',?,?)",
                   ((i * 300_000, 99 + i / 50) for i in range(51)))
    at = 50 * 300_000
    intervals = btc_intervals(db, at, lambda *_: 100.5)
    assert intervals["5m"]["close"] == 99.98
    assert intervals["5m"]["distance_source"] == "LIVE_TICKER"
    db.execute("DELETE FROM candles WHERE timestamp=300000")
    assert btc_intervals(db, at, lambda *_: None)["5m"]["status"] == "MISSING"


def test_margin_uses_marked_equity_and_reserves_full_open_margin():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE trading_meta(key,value);
        INSERT INTO trading_meta VALUES('initial_equity',1000);
        CREATE TABLE v093_trades(symbol,direction,margin_usd,entry_price,remaining_quantity,realized_pnl,status);
    """)
    caps = {"long_slots": 5, "short_slots": 5}
    mark = lambda *_: 100
    def size(symbol="new", direction="LONG", ticker=mark):
        return admission_margin(db, symbol, direction, 60_000, ticker, slots=caps)

    assert size() == 50
    db.execute("INSERT INTO v093_trades VALUES('open','SHORT',450,100,1,0,'ACTIVE')")
    assert size() is None
    assert size(ticker=lambda *_: 99) == pytest.approx((1001 - 0.0008 * 199) * 0.05)
    assert size("open", ticker=lambda *_: 99) is None
    db.execute("UPDATE v093_trades SET margin_usd=50,remaining_quantity=0")
    db.executemany("INSERT INTO v093_trades VALUES(?,'LONG',50,100,0,0,'ACTIVE')",
                   ((f"long-{i}",) for i in range(5)))
    assert size() is None
    assert size(direction="SHORT") == 50
    db.executemany("INSERT INTO v093_trades VALUES(?,'SHORT',50,100,0,0,'ACTIVE')",
                   ((f"short-{i}",) for i in range(4)))
    assert size(direction="SHORT") is None
    assert db.execute("SELECT COUNT(*) FROM v093_trades WHERE status='ACTIVE'").fetchone()[0] == 10
