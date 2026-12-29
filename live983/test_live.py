import unittest,sqlite3,tempfile,io
from unittest.mock import patch
from adapter import *
from shadow import queue,consume,baseline,assess,CFG,fetch,PAPER
from sizing import Instrument,grid,report
from parity import partial

def spec():
    return dict(symbol='TEST-SWAP-USDT',status='TRADING',contractMultiplier='0.01',minTradePrecision='0.1',
                filters=[dict(filterType='LOT_SIZE',minQty='0.001',maxQty='100',stepSize='0.001'),
                         dict(filterType='MIN_NOTIONAL',minNotional='0'),dict(filterType='MARKET_TRADING'),
                         dict(filterType='PRICE_FILTER',tickSize='0.01')],riskLimits=[dict(maxLeverage='10')])

def fill():
    return dict(symbol='TEST-SWAP-USDT',positionSide='LONG',side='BUY',id='1',isMaker=True,
                price='10',qty='4',commission='0.0001',commissionAsset='USDT',realizedPnl='0')

class Tests(unittest.TestCase):
    def setUp(self):
        self.s=Instrument(spec())
        self.db=sqlite3.connect(':memory:')
        self.j=Journal(self.db)
        self.l=OfflineLifecycle(self.j,'a','TEST-SWAP-USDT','LONG',self.s,D(10),D('.08'),D(9))
        self.book=dict(a=[['11','100']],b=[['10','1'],['9','1']],t=100)
    def tearDown(self):self.db.close()
    def test_equity(self):
        for n in (15,18,20,25,28,30,40,50,100):
            self.assertEqual(budget(D(n)),(D(n)/20,D(n)/4))
    def test_multiplier(self):
        with self.assertRaises(ValueError):Instrument(dict(spec(),contractMultiplier='0'))
        self.assertEqual(self.s.size(D(30),D(10)),(D('.75'),''))
        self.assertEqual(grid(D('.003'),D('.002')),D('.006'))
    def test_minimums(self):
        self.assertEqual(self.s.size(D(15),D(10000))[1],'MIN_QTY')
        self.s.minimum=D(10)
        self.assertEqual(self.s.size(D(30),D(10))[1],'MIN_NOTIONAL')
    def test_partial(self):
        self.assertEqual(self.s.exits(D('.002'),[11,12],1,[],D(9)),'TP2_MIN_QTY')
        self.assertEqual(partial([11,13],0,1,[12]),.75)
        self.assertEqual(partial([9,7],0,-1,[8]),.75)
        self.assertEqual(partial([9],0,-1,[]),.5)
    def test_post(self):
        for side in ('LONG','SHORT'):
            for kind in ('entry','tp'):
                x=plan('k','s',side,kind,D(1),D(5),D(1))[2]
                self.assertEqual((x['type'],x['timeInForce']),('LIMIT','POST_ONLY'))
                self.assertEqual(x['side']=='BUY',(side=='LONG')==(kind=='entry'))
    def test_reverse(self):
        with self.assertRaises(ValueError):plan('k','s','SHORT','tp',2,3,1)
    def test_exit(self):
        for k in ('trail','hard','emergency','stop_hit'):
            self.assertEqual(plan('a','s','SHORT',k,2,available=2)[2]['type'],'MARKET')
        with self.assertRaises(ValueError):replacement('k','s','LONG',1,10,9,1)
        self.assertEqual(replacement('k','s','LONG',1,9,10,1)[1],ALGO+'/update')
    def test_duplicate_and_capacity(self):
        self.j.reserve('a')
        for k in ('a','b'):
            with self.assertRaises(sqlite3.IntegrityError):self.j.reserve(k)
    def test_restart(self):
        with tempfile.TemporaryDirectory() as d:
            db=sqlite3.connect(d+'/state')
            Journal(db).reserve('a');db.close()
            db=sqlite3.connect(d+'/state')
            j=Journal(db)
            self.assertEqual(db.execute('select state from intents').fetchone()[0],'UNKNOWN')
            with self.assertRaises(sqlite3.IntegrityError):j.reserve('b')
            self.assertEqual(j.reconcile('a','CANCELED',0,0),'DONE')
            j.reserve('b');db.close()
    def test_maker_reject(self):
        for b in [(9,10,100),(9,11,-6000),(10,9,100)]:
            with self.assertRaises(ValueError):self.l.simulate(b,100,200)
        with self.assertRaises(ValueError):self.l.simulate((9,11,100),200,200)
    def test_lifecycle(self):
        self.l.simulate((9,11,100),100,200)
        x=fill()
        stop,cancel=self.l.entry_fill(x)
        self.assertEqual(stop[2]['type'],'STOP_MARKET')
        self.assertEqual(stop[2]['quantity'],'4')
        self.assertEqual(cancel[0],'DELETE')
        self.assertEqual(self.l.entry_fill(x),[])
        self.l.acknowledge(D('.04'),D('.04'),False)
        tp=self.l.rest_tp([11,13],0,[12],10,11)
        self.assertEqual(D(tp[2]['quantity']),3)
        self.l.exit_fill(dict(x,side='SELL',id='2',qty='3',price='11',realizedPnl='.03'))
        self.assertEqual(self.l.actual,D('.01'))
        self.assertEqual(self.j.totals()['net'],D('.0298'))
    def test_failed_protection(self):
        self.l.entry_fill(fill())
        self.assertEqual(self.l.acknowledge(D('.04'),0,False)[0][2]['type'],'MARKET')
    def test_fees(self):
        self.j.fill(fill(),self.s.mult)
        self.assertEqual(self.j.totals()['maker_pct'],100)
        self.assertEqual(self.j.totals(D('.001'))['savings'],D('.0003'))
        self.assertGreater(breakeven(D(10),1,D('.01'),D('.001')),10)
        self.assertLess(breakeven(D(10),-1,D('.01'),D('.001')),10)
    def test_timeout(self):
        self.assertEqual(self.l.timeout()[0],'GET')
        self.assertEqual(failure(429),'RATE_LIMIT')
        for c in (401,403):self.assertEqual(failure(c),'AUTH_BLOCK')
        for c in (None,500,408):self.assertEqual(failure(c),'UNKNOWN_RECONCILE')
    def test_queue(self):
        self.assertIsNone(queue(self.book,1,D(11),self.s.mult))
        self.assertIsNone(queue(self.book,-1,D(10),self.s.mult))
        row=dict(price='10',queue='1',cursor=100,qty='1',filled='0',sign=1)
        tape=[dict(t=101,p='10',q='200',ibm=True),dict(t=100,p='9',q='500',ibm=True)]
        self.assertFalse(consume(row,tape,self.s))
        tape=[dict(t=102,p='9',q='120',ibm=True)]
        self.assertEqual(consume(row,tape,self.s),D('.20'))
        self.assertFalse(consume(row,tape,self.s))
        self.assertIsNone(baseline(self.book['a'],2,self.s.mult))
    def test_shadow(self):
        t=dict(direction='LONG',entry_price=11,initial_stop=9,targets_json='[12,13,14]',opened_at_ms=0,symbol='x')
        r=assess(t,dict(barriers=[]),self.s,self.book,D(30),500)
        self.assertTrue(r['post_cross'])
        self.assertEqual(r['taker_vwap'],D(11))
    def test_isolation(self):
        self.assertIn('mode=ro',PAPER)
        self.assertFalse(CFG['execution'])
        with self.assertRaises(PermissionError):fetch(ORDER)
        with self.assertRaises(PermissionError):fetch('/api/v1/futures/balance')
    def test_gates(self):
        a=dict.fromkeys('authenticated ip_verified permissions no_transfer no_withdraw isolated hedged connected fresh clock_ok reconciled fees_known stops_valid spec_valid setup_valid partials_exact'.split(),True)
        a.update(positions=0,pending=0,kill=False,leverage=5,daily_loss=0,drawdown=0,equity=D(30),available=D(2))
        self.assertEqual(gate(a,CFG),'EXECUTION_LOCK')
        for k,v in a.items():
            if v is True:self.assertEqual(gate(dict(a,**{k:False}),CFG),k)
        for k,v,code in [('leverage',4,'LEVERAGE'),('available',1,'MARGIN'),('kill',True,'KILL'),
                         ('positions',1,'BUSY'),('daily_loss',D('.03'),'DAILY'),('drawdown',D('.1'),'DRAWDOWN')]:
            self.assertEqual(gate(dict(a,**{k:v}),CFG),code)

from safety import Risk,StreamState,account
class Safety(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        self.db.execute('create table candles(symbol,interval,timestamp,close)')
        self.r=Risk('x','LONG',D(100),D(98),D('99.5'),1,D('.01'),D(1),D('.01'),D('.001'))
    def tearDown(self):self.db.close()
    def quote(self,p,stamp):
        return self.r.evaluate(self.db,D(p),D(p)+1,stamp,D(1),D('-.01'),[D(104)])
    def test_candle(self):
        self.db.execute("insert into candles values('x','15m',0,97)")
        self.assertEqual(self.quote(97,899999),'stop_hit')
        self.assertEqual(self.quote(97,900000),'stop_hit')
    def test_equal(self):
        self.db.execute("insert into candles values('x','15m',0,98)")
        self.assertEqual(self.quote(98,2),'stop_hit')
    def test_ob(self):
        self.assertEqual(self.quote(102,10)['stop'],99.5)
        self.assertIsNone(self.quote('99.5',10))
        self.assertEqual(self.quote('99.5',11),'stop_hit')
    def test_hard(self):
        self.assertEqual(self.quote(94,2),'hard')
    def test_tp(self):
        tp=[104,106,108]
        self.assertEqual(self.r.target_filled(1,tp,[],10)['stop'],100.12)
        self.assertIsNone(self.r.target_filled(2,tp,[],12))
        self.assertEqual(self.r.target_filled(3,tp,[102],13)['stop'],102)
        self.assertEqual(self.quote(102,14),'trail')
    def test_stream(self):
        s=StreamState()
        s.reconnect()
        self.assertFalse(s.accept(1,1,1))
        s.restore(True,True,1)
        self.assertTrue(s.accept(2,2,2))
        self.assertFalse(s.accept(2,2,2))
        self.assertFalse(s.accept(4,4,4))
        s.reconnect()
        self.assertFalse(s.accept(5,5,5))
    def test_compound(self):
        a=account(D(-9),D(-2),D(-1),D(20),D(30))
        self.assertEqual(budget(a['equity']),(D('.90'),D('4.5')))
        self.assertEqual(a['drawdown'],D('.4'))

import provision
class Auth(unittest.TestCase):
    @patch('provision.http.client.HTTPSConnection')
    @patch('provision.os.getuid',return_value=0)
    @patch('provision.LOCK')
    def test_denied(self,lock,uid,conn):
        lock.is_file.return_value=True
        conn.return_value.getresponse.return_value.status=403
        with self.assertRaises(ValueError):provision.verify(['fixture','private'],False)
        self.assertEqual(conn.return_value.request.call_count,1)
        self.assertEqual(conn.return_value.request.call_args.args[0],'GET')
    @patch('provision.http.client.HTTPSConnection')
    @patch('provision.os.getuid',return_value=0)
    @patch('provision.LOCK')
    def test_no_lock(self,lock,uid,conn):
        lock.is_file.return_value=False
        with self.assertRaises(ValueError):provision.verify(['fixture','private'],False)
        conn.assert_not_called()
    @patch('provision.http.client.HTTPSConnection')
    @patch('provision.os.getuid',return_value=0)
    @patch('provision.LOCK')
    @patch('sys.stdout',new_callable=io.StringIO)
    def test_get_only(self,out,lock,uid,conn):
        lock.is_file.return_value=True
        reply=conn.return_value.getresponse.return_value
        reply.status=200
        reply.read.side_effect=[json.dumps({'code':200,'data':{'permissions':{'contract':{'accessMode':'READ_ONLY'}}}}),
                                '[{"coin":"USDT","balance":"123456"}]','[]']
        provision.verify(['fixture','private'],False)
        self.assertEqual(conn.return_value.request.call_count,3)
        for call in conn.return_value.request.call_args_list:
            self.assertEqual(call.args[0],'GET')
            self.assertIn('signature=',call.args[1])
        for x in ('123456','private','fixture'):self.assertNotIn(x,out.getvalue())
