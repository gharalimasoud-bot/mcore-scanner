import io,json,unittest
from unittest.mock import patch,MagicMock
import inspect_demo as v

class ReadOnly(unittest.TestCase):
    def probe(self, status=200, lock=True):
        raw = io.BytesIO(b'["SENSITIVE","PRIVATE"]')
        responses = [
            [{'coin':'USDT','balance':'765432','accountId':'12345678'}],
            {'code':200,'data':{'userId':'987654','permissions':{'contract':{'accessMode':'READ_WRITE'}}}},
            {'code':200,'data':[{'accountType':'FUTURES','coin':'TBV_USDT','change':'23456'}]},
            [{'coin':'USDC'}]]
        with patch.object(v,'locked',return_value=lock), patch.object(v.sys,'stdin') as stdin, patch.object(v.http.client,'HTTPSConnection') as conn:
            stdin.buffer=raw
            client=conn.return_value
            client.getresponse.return_value.status=status
            client.getresponse.return_value.read.side_effect=[json.dumps(x) for x in responses]
            out=v.check()
            self.assertTrue(all(c.args[0]=='api.toobit.com' for c in conn.call_args_list))
            return out,client.request.call_args_list

    def test_sanitized(self):
        out,calls=self.probe()
        for value in ('TBV_USDT','USDT','USDC','FUTURES','READ_WRITE'):
            self.assertIn(value,out)
        for value in ('765432','12345678','987654','23456','PRIVATE','SENSITIVE'):
            self.assertNotIn(value,out)
        self.assertEqual(len(calls),4)
        for c,(_,path,prefix) in zip(calls,v.CHECKS):
            self.assertEqual(c.args[0],'GET')
            self.assertTrue(c.args[1].startswith(path+'?'+prefix+'timestamp='))
    def test_stop(self):
        for status in (302,401,403,429,500):
            self.assertEqual(len(self.probe(status)[1]),1)
    def test_lock(self):
        self.assertFalse(self.probe(lock=False)[1])
    def test_redact(self):
        for x in ('SENSITIVE','PRIVATE','A12345678','A\nB',12345678):
            self.assertIn('[redacted]',v.describe(0,[{'coin':x}],['SENSITIVE','PRIVATE']))
    def test_no_inference(self):
        self.assertIn('not supplied',v.describe(0,[{'coin':'USDT'}],[]))
        self.assertIn('empty',v.describe(2,{'code':200,'data':[]},[]))
