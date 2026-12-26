"""Run from a generated disposable copy only."""
import os,sys,sqlite3,unittest,asyncio
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
os.environ.update(MCORE_NATIVE_HOURLY='1',MCORE_TARGET_ENGINE='C2',MCORE_NATIVE_ADMISSION='1')
from app import demo
from app.main import app
from app.core import database
from app.trading import native_execution as ex, v093_service as ledger
from app.strategy.ob_hybrid import Trade
from types import SimpleNamespace
from decimal import Decimal
from fastapi.testclient import TestClient
import tempfile

class Tests(unittest.TestCase):
 def setUp(self):
    self.dir=tempfile.TemporaryDirectory()
    self.addCleanup(self.dir.cleanup)
    self.assertEqual(database.DB_PATH.name,'simulation.db')
    database.DB_PATH=Path(self.dir.name)/'simulation.db'
    self.db=sqlite3.connect(database.DB_PATH)
    self.addCleanup(self.db.close)
    demo.init()
    demo.books.clear()
    demo.tapes.clear()
    demo.specs['ABC']=SimpleNamespace(mult=Decimal('1'),step=Decimal('.001'))
    self.setup=dict(symbol='ABC',native_confirmation_cursor_ms=-900000,direction='LONG',ob_id='a',expires_at_ms=200000)
    self.book=(100,101,1000,1000)
 def test_boot(self):
    database.init_db()
    ledger.init_v093_schema()
    self.assertEqual(ledger.account_values(),(1000.,0.,0.))
    c=TestClient(app)
    self.assertEqual(c.get('/api/demo-costs').json()['fees'],0)
    self.assertEqual(c.get('/api/health').status_code,200)
    self.assertIn('mode984',c.get('/').text)
    self.assertEqual(c.get('/api/v093/trades/history').json()['total'],0)
 def test_rest(self):
    self.assertIsNone(demo.pending(self.db,self.setup,101,self.book))
    demo.books['ABC']=dict(t=1400,b=[[100,2]],a=[[101,1]])
    self.assertIsNone(demo.pending(self.db,self.setup,None,(100,101,1500,1500)))
    demo.tapes['ABC']=[dict(t=1550,p='99',q='3',ibm=True)]
    self.assertEqual(demo.pending(self.db,self.setup,None,(98,99,1600,1600)),100)
 def test_short(self):
    self.setup.update(direction='SHORT')
    demo.pending(self.db,self.setup,100,self.book)
    demo.books['ABC']=dict(t=1400,b=[[100,2]],a=[[101,1]])
    demo.pending(self.db,self.setup,None,(100,101,1500,1500))
    demo.tapes['ABC']=[dict(t=1550,p='102',q='3',ibm=False)]
    self.assertEqual(demo.pending(self.db,self.setup,None,(102,103,1700,1700)),101)
 def test_expiry(self):
    demo.pending(self.db,self.setup,101,self.book)
    self.assertIsNone(demo.pending(self.db,self.setup,None,(98,99,17000,17000)))
 def test_funding(self):
    self.db.executescript("""create table v093_trades(trade_id,symbol,direction,initial_quantity,opened_at_ms,closed_at_ms,realized_pnl);
      insert into v093_trades values('a','ABC','LONG',10,1,null,0),('b','ABC','SHORT',10,1,null,0),('c','ABC','LONG',10,120,null,0);
      create table v093_trade_events(id,trade_id,event_type,timestamp_ms,details_json);
      insert into v093_trade_events values(1,'a','TP1',80,'{"fill_quantity":5}');""")
    for i in [1,1,2]:
        demo.settle(self.db,'ABC',dict(id=i,settleTime=100,settleRate='.001',symbol='ABC'),100)
    self.assertEqual(self.db.execute('select realized_pnl from v093_trades order by trade_id').fetchall(),[(-.5,),(1.,),(0,)])
 def test_depth(self):
    demo.specs['A']=SimpleNamespace(mult=Decimal('.1'))
    demo.books['A']=dict(t=1000,b=[[10,10],[9,20]],a=[[11,10],[12,20]])
    self.assertEqual(demo.sweep('A',1,2,10,1100),(9.5,1))
    self.assertEqual(demo.sweep('A',-1,2,11,1100),(11.5,1))
    self.assertEqual(demo.sweep('A',1,4,10,1100),(10,None))
    self.assertEqual(demo.sweep('A',1,2,10,6100),(10,None))
 def test_target(self):
    tr=Trade('test','ABC','LONG',100,20,5)
    tr.stop=tr.initial_stop=95
    tr.targets=[102,104,106]
    tr.dynamic={'barriers':[]}
    tr.price_tick=Decimal('.01')
    tr.realized_pnl=-.02
    ex.execute_quote(tr,(102,103,20,20),20)
    self.assertEqual(tr.target_index,0)
    ex.execute_quote(tr,(103,104,30,30),30)
    self.assertEqual(tr.target_index,1)
    self.assertAlmostEqual(tr.realized_pnl,1-.02-51*.0002)
 def test_links(self):
    s=Path('app/web/index.html').read_text()
    self.assertIn('selected value="/demo/"',s)
    self.assertIn('selected value="/"',Path('paper.html').read_text())
    for name in ['index.html','chart.js','chart.html']:
        content=Path('app/web',name).read_text()
        self.assertNotRegex(content,r"""['"`]/(api/|chart)""")
        self.assertNotIn('/demo/api/demo/',content)
        self.assertNotIn('/demo/chart/demo/',content)
 def test_marker(self):
    database.init_db()
    ledger.init_v093_schema()
    from app.trading.strategy_markers import record
    self.assertIn("v0.984",record())
    self.assertIsNone(record())
    c=TestClient(app)
    self.assertIn("v0.984",c.get('/api/v093/equity-history').text)
    self.assertEqual(c.get('/api/v093/overview').status_code,200)
 def test_short_target(self):
    tr=Trade('test','ABC','SHORT',100,20,5)
    tr.stop=tr.initial_stop=105
    tr.targets=[98,96,94]
    tr.dynamic={'barriers':[]}
    tr.price_tick=Decimal('.01')
    tr.realized_pnl=-.02
    ex.execute_quote(tr,(96,97,30,30),30)
    self.assertEqual(tr.target_index,1)
    self.assertAlmostEqual(tr.realized_pnl,1-.02-49*.0002)
 def test_partial_entry_and_queue(self):
    from app.trading.demo_sizing import Instrument
    from unittest.mock import patch
    demo.specs['ABC']=SimpleNamespace(mult=Decimal('1'),step=Decimal('0.1'),size=lambda equity,p:(Decimal('2.5'),''))
    demo.pending(self.db,self.setup,101,self.book)
    demo.books['ABC']=dict(t=1400,b=[[100,2]],a=[[101,1]])
    demo.pending(self.db,self.setup,None,(100,101,1500,1500))
    demo.tapes['ABC']=[dict(t=1550,p='99',q='2',ibm=True)]
    self.assertIsNone(demo.pending(self.db,self.setup,None,(98,99,1600,1600)))
    demo.tapes['ABC'].append(dict(t=1650,p='99',q='0.5',ibm=True))
    self.assertEqual(demo.pending(self.db,self.setup,None,(98,99,1700,1700)),100)
    with patch.dict(demo.health,spec_ms=demo.now()):
        self.assertEqual(demo.size('ABC',100,1000,self.db,'a'),10)
    demo.filled(self.db,'a',1700)
    self.assertEqual(tuple(self.db.execute("select filled,requested from demo_attempts").fetchone()),(.5,2.5))
 def test_no_tape_no_fill(self):
    demo.pending(self.db,self.setup,101,self.book)
    self.assertIsNone(demo.pending(self.db,self.setup,None,(97,98,1500,1500)))
 def test_residual(self):
    self.assertEqual(demo.split('ABC',.003,.75),2/3)
    self.assertEqual(demo.split('ABC',.001,.5),0)
 def test_ledger(self):
    database.init_db()
    ledger.init_v093_schema()
    self.assertEqual(ledger.remaining_margin_usd(dict(status='ACTIVE',initial_quantity=5,remaining_quantity=2,margin_usd=50)),20)
    self.assertEqual(demo.stats()['fees'],0)
 def test_cancel_on_restart(self):
    demo.pending(self.db,self.setup,101,self.book)
    self.db.commit()
    demo.init()
    self.assertEqual(self.db.execute('select state from demo_orders').fetchone()[0],'restart_cancel')
if __name__=='__main__':unittest.main()
