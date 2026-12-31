"""Entry-only veto. No quote fetching or order management."""
from decimal import Decimal
from math import isfinite

BAR = 900000

def check(db, setup, stamp):
    confirmed = setup['retest_confirmed_at_ms']
    if confirmed is None or stamp < confirmed:
        return 'OB_CONFIRMATION_MISSING'
    if stamp - confirmed >= 180000:
        return None
    row = db.execute("SELECT close FROM candles WHERE symbol=? AND interval='15m' AND timestamp=?",
                     (setup['symbol'], stamp // BAR * BAR - BAR)).fetchone()
    high, low = setup['ob_high'], setup['ob_low']
    if (not row or not all(v and isfinite(v) and v > 0 for v in (high, low, row[0]))
            or high <= low or setup['direction'] not in ('LONG', 'SHORT')):
        return 'OB_DEPTH_MISSING'
    h, l, c = map(lambda v: Decimal(str(v)), (high, low, row[0]))
    depth = h - c if setup['direction'] == 'LONG' else c - l
    if 100 * depth < 15 * (h - l):
        return 'OB_SHALLOW_15_FAST_3M'
    return None
