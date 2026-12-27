"""Pure V2 serialization. Never contacts an exchange or writes a signed request."""
from hashlib import sha256
import hmac
from urllib.parse import urlencode
from account import market
from router import ORDER,ALGO


def encode(intent,secret,stamp):
    method,path,fields=intent
    permitted={('GET',ORDER),('DELETE',ORDER),('POST',ORDER),
               ('GET',ALGO),('DELETE',ALGO),('POST',ALGO),('POST',ALGO+'/update')}
    if (method,path) not in permitted or fields.get('category')!='USDT':
        raise ValueError('unrecognized operation')
    if path!=ALGO+'/update':market(fields['symbol'])
    if any(x in fields for x in ('timestamp','recvWindow','signature','apiKey')):
        raise ValueError('untrusted envelope')
    raw=urlencode(dict(fields,recvWindow=5000,timestamp=int(stamp))).encode('ascii')
    return method,path,raw+b'&signature='+hmac.new(secret,raw,sha256).hexdigest().encode('ascii')
