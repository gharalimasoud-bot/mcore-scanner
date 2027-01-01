"""Publish only dashboard fields. No engine hooks or write access required."""
import json, os, sqlite3, time
from pathlib import Path

def read(path, demo):
    db = sqlite3.connect('file:/opt/'+path+'?mode=ro', uri=True, timeout=.3)
    db.row_factory = sqlite3.Row
    db.execute('pragma query_only=on')
    db.execute('begin')
    rows = {r['ob_id']:dict(r) for r in db.execute("""
        select ob_id,symbol,direction,entry,ob_low,ob_high,created_at_ms,
        expires_at_ms,retest_confirmed_at_ms,status,native_entry_reason,
        native_entry_reason_at_ms,score,direction_score,last_touch_at_ms,touch_count
        from ob_setups order by created_at_ms desc limit 2500""")}
    for r in db.execute('select ob_id,opened_at_ms,entry_price,status from v093_trades order by opened_at_ms'):
        if r['ob_id'] in rows:
            rows[r['ob_id']]['trade'] = dict(r)
    if demo:
        for r in db.execute("""select o.ob_id,o.ts,o.price,o.state,e.reason,r.route,r.bid,r.ask
            from demo_orders o left join demo_evidence e using(ob_id,ts)
            left join demo_routes r using(ob_id,ts) order by o.ts desc limit 3000"""):
            if r['ob_id'] in rows:
                rows[r['ob_id']].setdefault('order',dict(r))
    db.close()
    return rows

paper = read('mcore-v0980-native/data/mcore-v0980-native.db',False)
demo = read('mcore-sim984/data/simulation.db',True)
dest = Path(os.environ['STATE_DIRECTORY'])
tmp = dest/'next.json'
tmp.write_text(json.dumps(dict(asof=int(time.time()*1000),Paper=list(paper.values()),Demo=list(demo.values())),separators=(',',':')))
tmp.chmod(0o644)
tmp.replace(dest/'status.json')
