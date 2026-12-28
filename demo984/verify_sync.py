"""Loopback-only deployment check, comparing decisions independently of fills."""
import json
import urllib.request
import time

def api(port,path):
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/'+path,timeout=6) as f:
        return json.load(f)

def read(port):
    rows=api(port,'v093/setups')['setups']
    keys=('symbol','direction','ob_low','ob_high','entry','score','direction_score',
          'native_confirmation_cursor_ms','status','retest_confirmed_at_ms','expires_at_ms')
    return {r['ob_id']:tuple(r[k] for k in keys) for r in rows}

if __name__=='__main__':
    for attempt in range(4):
        a,b=read(8000),read(8194)
        h=api(8194,'shared-input')
        if a==b and h['healthy'] and h['difference']==0 and api(8000,'v093/overview')['setup_counts']==h['counts']:
            print('Aligned',len(a),h)
            break
        time.sleep(2)
    else:raise RuntimeError('Check feed freshness and setup IDs')
