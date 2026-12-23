"""One shared decision for entry, dashboard and offline ledger migration."""
M15 = 900000
LIMIT = 35

def snapshot(db, stamp):
    end = stamp // M15 * M15
    # Compare against the previous closed universe while a new bar is arriving.
    rows = db.execute("""SELECT symbol,timestamp,open,close FROM candles
        WHERE interval='15m' AND timestamp>=? AND timestamp<?""",(end-5*M15,end))
    bars = {}
    for symbol,ts,op,close in rows:
        if ts % M15 == 0 and op > 0 and close > 0:
            bars.setdefault(symbol,{})[(end-ts)//M15] = (op,close)
    previous = sum(2 in v for v in bars.values())
    full = [v for v in bars.values() if all(i in v for i in (1,2,3,4))]
    count = len(full)
    ready = bool(previous and count and count*100 >= previous*95)
    result = dict(through_ms=end, markets=count, ready=ready, blocked=[], limit=LIMIT)
    for side,sign in [('LONG',1),('SHORT',-1)]:
        aligned = [sum(sign*(v[1][1]-v[i][0])>0 for v in full) for i in (1,4)]
        result[side] = [100*x/count for x in aligned] if count else []
        if ready and max(aligned)*100 < LIMIT*count:
            result['blocked'].append(side)
    return result
