"""Fixed signed GET diagnostics. Never print raw responses, IDs or balances."""
import hashlib
import hmac
import http.client
import json
import re
import resource
import sys
import time
from pathlib import Path

CHECKS = (
    ('V1 USDT-M', '/api/v1/futures/balance', ''),
    ('V2 permissions', '/api/v2/user/query-api', ''),
    ('V2 FUTURES history sample', '/api/v2/account/balance-flow', 'accountType=FUTURES&limit=20&'),
    ('V1 USDC-M', '/api/v1/futures/balance', 'category=USDC&'),
)


def locked():
    return Path('EXECUTION_LOCK').is_file() and not Path('KILL').exists()


def labels(rows, fields, credentials):
    found = set()
    for row in rows:
        for field in fields:
            value = row.get(field)
            if value is None:
                continue
            if (isinstance(value, str) and re.fullmatch('[A-Z][A-Z0-9_]{0,19}', value)
                    and not re.search('[0-9]{6}', value)
                    and all(x.upper() not in value for x in credentials)):
                found.add(value)
            else:
                found.add('[redacted]')
    return ', '.join(sorted(found)[:30]) or 'not supplied'


def describe(index, payload, credentials):
    if isinstance(payload, dict):
        if str(payload.get('code')) != '200':
            return 'API error or unknown envelope'
        payload = payload.get('data')
    if index == 1:
        access = payload['permissions']['contract']['accessMode']
        return 'contract access ' + (access if access in ('READ_ONLY', 'READ_WRITE', 'NONE') else 'unknown')
    if not isinstance(payload, list) or not all(isinstance(x, dict) for x in payload):
        return 'unknown response'
    if not payload:
        return 'empty result'
    coins = labels(payload, ('coin','tokenId','asset','currency','marginToken'), credentials)
    types = labels(payload, ('accountType','accountCategory','category'), credentials)
    return 'assets ' + coins + ' | returned account types/categories ' + types


def check():
    if not locked():
        return 'Check disabled'
    creds = json.loads(sys.stdin.buffer.readline(4096))
    if not isinstance(creds, list) or len(creds) != 2 or not all(
            isinstance(s,str) and re.fullmatch(r'[!-~]{1,512}',s) for s in creds):
        return 'Invalid input'
    key, secret = creds
    results = []
    for i, (name, path, prefix) in enumerate(CHECKS):
        if not locked():
            return 'Check disabled'
        conn = http.client.HTTPSConnection('api.toobit.com', timeout=10)
        try:
            q = prefix + 'timestamp=' + str(time.time_ns()//1000000) + '&recvWindow=5000'
            sig = hmac.new(secret.encode(),q.encode(),hashlib.sha256).hexdigest()
            conn.request('GET', path+'?'+q+'&signature='+sig, headers={'X-BB-APIKEY':key})
            r = conn.getresponse()
            if r.status != 200:
                results.append(name+' HTTP '+str(r.status)+' | stopping')
                break
            result = describe(i,json.loads(r.read(1048576)),creds)
            results.append(name+' | '+result)
            if result.startswith('API error'):
                break
        except Exception:
            results.append(name+' | check failed, details withheld')
            break
        finally:
            conn.close()
    return '\n'.join(results)


if __name__ == '__main__':
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    try:
        print(check())
    except Exception:
        print('Check failed, details withheld')
    print('Read only. Demo routing unverified. No orders.')
