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


def retry(db, setup, stamp, evaluation):
    """Only a prior shallow veto arms this rule. The caller verifies a fresh crossing."""
    import json
    source = setup.get('shallow_source')
    if not source and not setup.get('native_entry_reason_at_ms'):
        return None, evaluation, None
    first = source or db.execute("""SELECT timestamp_ms,details_json FROM v093_setup_events
        WHERE ob_id=? AND event_type='ENTRY_REJECTED' AND timestamp_ms<?
        AND json_extract(details_json,'$.reason')='OB_SHALLOW_15_FAST_3M'
        ORDER BY timestamp_ms,id LIMIT 1""", (setup['ob_id'],stamp)).fetchone()
    if not first:
        return None, evaluation, None
    rejected, raw = first
    score = json.loads(raw).get('original_dir')
    if not isinstance(score,(float,int)) or not 60 <= score <= 80:
        return 'OB_RETRY_INVALID_DIR', evaluation, None
    start, end = rejected//BAR*BAR, stamp//BAR*BAR
    if end <= start:
        return 'OB_RETRY_WAIT_CLOSE', evaluation, None
    h,l = map(lambda v: Decimal(str(v)), (setup['ob_high'],setup['ob_low']))
    long = setup['direction']=='LONG'
    maximum = Decimal(0)
    expected = start
    for ts, value in db.execute("""SELECT timestamp,close FROM candles
        WHERE symbol=? AND interval='15m' AND timestamp>=? AND timestamp<? ORDER BY timestamp""",
        (setup['symbol'],start,end)):
        if ts != expected or not value or not isfinite(value) or value<=0 or h<=l:
            return 'OB_RETRY_DATA_GAP', evaluation, None
        expected += BAR
        c = Decimal(str(value))
        maximum = max(maximum, (h-c if long else c-l)/(h-l))
    if expected != end:
        return 'OB_RETRY_DATA_GAP', evaluation, None
    if maximum > Decimal('.75'):
        return 'OB_RETRY_TOO_DEEP', evaluation, None
    if maximum < Decimal('.50'):
        return 'OB_RETRY_WAIT_DEPTH', evaluation, None
    if not evaluation:
        return 'EVALUATION_MISSING', evaluation, None
    key = setup['direction'].lower()+'_score'
    info = dict(rejected_ms=rejected, depth=float(maximum), original_dir=score,
                current_dir=evaluation.get(key))
    return None, {**evaluation, key:score}, info
