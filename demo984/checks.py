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
    demo.feed.depths.clear()
    demo.feed.prints.clear()
    demo.exit_queue.clear()
    demo.books.clear()
    demo.tapes.clear()
    demo.specs['ABC']=SimpleNamespace(mult=Decimal('1'),step=Decimal('.001'))
    self.setup=dict(symbol='ABC',native_confirmation_cursor_ms=-900000,direction='LONG',ob_id='a',expires_at_ms=200000)
    self.book=(100,101,1000,1000)
 def quiet_order(self):
    self.setup['direction']='SHORT'
    self.db.execute('''create table ob_setups(ob_id,symbol,direction,status,expires_at_ms,
        retest_confirmed_at_ms,native_confirmation_cursor_ms)''')
    self.db.execute("insert into ob_setups values('a','ABC','SHORT','WAITING_1M_RETEST',200000,1,-900000)")
    demo.pending(self.db,self.setup,100,self.book)
    self.db.commit()
 def test_quiet_market_watch_never_fills(self):
    from unittest.mock import patch
    self.quiet_order()
    demo.feed.ingest(dict(symbol='ABC',topic='depth',data=[dict(t=1450,b=[[100,5]],a=[[101,7]])]))
    demo.tapes['ABC']=[dict(t=1600,ibm=False,p='102',q='1')]
    with patch.object(demo.feed,'clock',return_value=1900):
        self.assertIn('ABC',demo.feed.watch())
    self.assertEqual(self.db.execute("select queued_ms,initial_ahead,confirm_ms from demo_match").fetchone(),(1450,'7',None))
    self.assertEqual(self.db.execute('select state from demo_orders').fetchone()[0],'pending')
    self.assertEqual(demo.pending(self.db,self.setup,None,(102,103,2000,2125)),101)
 def test_quiet_rest_window_and_no_duplicate(self):
    self.quiet_order()
    for stamp in (1200,2200):
        demo.books['ABC']=dict(t=stamp,b=[[100,1]],a=[[101,7]])
        demo.prime_depth(self.db,2000)
        self.assertIsNone(self.db.execute("select queued_ms from demo_match").fetchone()[0])
    demo.prime_depth(self.db,2300)
    demo.books['ABC']=dict(t=2400,b=[[100,1]],a=[[101,99]])
    demo.prime_depth(self.db,2500)
    self.assertEqual(self.db.execute("select source,queued_ms,initial_ahead from demo_evidence,demo_match").fetchone(),('REST',2200,'7'))
    self.assertIsNone(demo.pending(self.db,self.setup,None,(102,103,2600,2600)))
 def test_quiet_timeout_and_post_only(self):
    self.quiet_order()
    demo.books['ABC']=dict(t=1600,b=[[101,2]],a=[[102,1]])
    demo.prime_depth(self.db,7200)
    self.assertEqual(self.db.execute('select state from demo_orders').fetchone()[0],'pending')
    demo.books['ABC']['t']=8000
    demo.prime_depth(self.db,8200)
    self.assertEqual(self.db.execute('select state from demo_orders').fetchone()[0],'post_only')
 def test_quiet_writer_busy(self):
    self.quiet_order()
    demo.books['ABC']=dict(t=1600,b=[[100,1]],a=[[101,2]])
    self.db.execute('begin immediate')
    try:
        from unittest.mock import patch
        with patch.object(demo.feed,'clock',return_value=1900):
            demo.feed.watch()
    finally:
        self.db.rollback()
    self.assertIsNone(self.db.execute("select queued_ms from demo_match").fetchone()[0])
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
 def prepare_hybrid(self):
    demo.specs['ABC']=SimpleNamespace(tick=Decimal('.1'),mult=Decimal('1'),step=Decimal('.01'),size=lambda *a:(Decimal('2'),''))
    self.setup['entry']=99
 def test_direct_one_tick(self):
    self.prepare_hybrid()
    self.assertEqual(demo.hybrid(self.db,self.setup,100.1,(100,100.1,1000,1000)),100.1)
    self.assertEqual(demo.entry_rate(self.db,'a'),demo.TAKER)
    from unittest.mock import patch
    with patch.dict(demo.health,spec_ms=demo.now()):
        self.assertAlmostEqual(demo.size('ABC',100.1,1000,self.db,'a'),40.04)
 def test_first_quote_uncapped(self):
    self.prepare_hybrid()
    self.assertIsNone(demo.hybrid(self.db,self.setup,101,self.book))
    self.assertEqual(self.db.execute("select price from demo_orders").fetchone()[0],100.9)
    self.assertEqual(demo.hybrid(self.db,self.setup,None,(101,102,1001,1001)),102)
    self.assertIsNone(demo.hybrid(self.db,self.setup,None,(101,102,1800,1800)))

 def test_short_inside(self):
    self.prepare_hybrid()
    self.setup.update(direction='SHORT',entry=101)
    self.assertIsNone(demo.hybrid(self.db,self.setup,100,self.book))
    demo.books['ABC']=dict(t=1400,b=[[100,2]],a=[[101,1]])
    demo.tapes['ABC']=[dict(t=1500,p='100.2',q='1',ibm=False)]
    self.assertEqual(demo.hybrid(self.db,self.setup,None,(100.2,101,1600,1600)),100.1)
    self.assertEqual(demo.entry_rate(self.db,'a'),demo.MAKER)
 def test_blocked_post_only(self):
    self.prepare_hybrid()
    demo.hybrid(self.db,self.setup,101,self.book)
    demo.books['ABC']=dict(t=1400,b=[[100,2]],a=[[100.9,1]])
    self.assertEqual(demo.hybrid(self.db,self.setup,None,(100,100.9,1500,1500)),100.9)

    self.assertEqual(demo.entry_rate(self.db,'a'),demo.TAKER)
 def test_deep_cancel_at_edge(self):
    self.prepare_hybrid()
    self.setup.update(entry=100.9,ob_low=99)
    self.assertIsNone(demo.hybrid(self.db,self.setup,101,self.book))
    demo.books['ABC']=dict(t=1400,b=[[100,2]],a=[[100.9,1]])
    self.assertEqual(demo.hybrid(self.db,self.setup,None,(100,100.9,1500,1500)),100.9)
    self.assertEqual(demo.entry_rate(self.db,'a'),demo.TAKER)
    self.assertIsNone(demo.hybrid(self.db,self.setup,None,(100,100.9,1501,1501)))
 def test_short_fallback(self):
    self.prepare_hybrid()
    self.setup.update(direction='SHORT',entry=101)
    demo.hybrid(self.db,self.setup,100,self.book)
    self.assertIsNone(demo.hybrid(self.db,self.setup,None,(101,102,1100,1100)))
    self.assertEqual(demo.hybrid(self.db,self.setup,None,(99,100,1150,1150)),99)
 def test_grace(self):
    from common_feed import FIELDS,signals,WAIT
    self.db.execute('create table if not exists v093_setup_events(id,ob_id,event_type,timestamp_ms,details_json)')
    self.db.execute('create table ob_setups ('+','.join(FIELDS)+',entry_activated_at_ms)')
    self.db.execute("insert into ob_setups(ob_id,status,entry_activated_at_ms,expires_at_ms,retest_confirmed_at_ms,native_confirmation_cursor_ms) values ('a','ACTIVE',1000,30000,500,500)")
    self.assertEqual(signals(self.db,15999)[0]['status'],WAIT)
    self.db.execute('''INSERT INTO v093_setup_events VALUES(1,'a','ENTRY_REJECTED',650,'{"reason":"OB_SHALLOW_15_FAST_3M","original_dir":63}')''')
    self.assertEqual(signals(self.db,15999)[0]['shallow_source'][0],650)
    self.assertFalse(signals(self.db,16000))
    self.db.execute("update ob_setups set status='INVALIDATED'")
    self.assertFalse(signals(self.db,1200))
 def test_target(self):
    tr=Trade('test','ABC','LONG',100,20,5)
    tr.stop=tr.initial_stop=95
    tr.targets=[102,104,106]
    tr.dynamic={'barriers':[]}
    tr.price_tick=Decimal('.01')
    tr.realized_pnl=-.02
    ex.execute_quote(tr,(102,103,20,20),20)
    self.assertEqual(tr.target_index,1)
    ex.execute_quote(tr,(103,104,30,30),30)
    self.assertEqual(tr.target_index,1)
    self.assertAlmostEqual(tr.realized_pnl,1-.02-51*.0008)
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
    self.assertAlmostEqual(tr.realized_pnl,1-.02-49*.0008)
 def test_partial_entry_and_queue(self):
    from app.trading.demo_sizing import Instrument
    from unittest.mock import patch
    demo.specs['ABC']=SimpleNamespace(mult=Decimal('1'),step=Decimal('0.1'),size=lambda equity,p:(Decimal('2.5'),''))
    demo.pending(self.db,self.setup,101,self.book)
    demo.books['ABC']=dict(t=1400,b=[[100,2]],a=[[101,1]])
    demo.pending(self.db,self.setup,None,(100,101,1500,1500))
    demo.tapes['ABC']=[dict(t=1550,p='100',q='2',ibm=True)]
    self.assertIsNone(demo.pending(self.db,self.setup,None,(98,99,1600,1600)))
    demo.tapes['ABC'].append(dict(t=1650,p='99',q='0.5',ibm=True))
    self.assertEqual(demo.pending(self.db,self.setup,None,(98,99,1700,1700)),100)
    with patch.dict(demo.health,spec_ms=demo.now()):
        self.assertEqual(demo.size('ABC',100,1000,self.db,'a'),10)
    demo.filled(self.db,'a',1700)
    self.assertEqual(tuple(self.db.execute("select filled,requested from demo_attempts").fetchone()),(.5,2.5))
 def test_hype_through_not_double_debited(self):
    from unittest.mock import patch
    demo.specs['ABC']=SimpleNamespace(mult=Decimal('1'),step=Decimal('0.1'),size=lambda equity,p:(Decimal('3.6'),''))
    demo.pending(self.db,self.setup,69.336,(69.335,69.336,1000,1125))
    demo.books['ABC']=dict(t=1400,b=[[69.335,'6793.2']],a=[[69.336,1]])
    demo.pending(self.db,self.setup,None,(69.335,69.336,1500,1625))
    demo.tapes['ABC']=[dict(t=1600,p='69.334',q='9',ibm=True)]
    self.assertIsNone(demo.pending(self.db,self.setup,None,(69.334,69.335,1650,1775)))
    self.assertEqual(demo.pending(self.db,self.setup,None,(69.332,69.333,1700,1825)),69.335)
    with patch.dict(demo.health,spec_ms=demo.now()):
        self.assertAlmostEqual(demo.size('ABC',69.335,1000,self.db,'a'),3.6*69.335/5)
    self.assertEqual(self.db.execute("select through_qty,confirm_ms from demo_match").fetchone(),('9',1700))
 def test_queue_rejects_bad_evidence(self):
    demo.pending(self.db,self.setup,101,self.book)
    demo.books['ABC']=dict(t=1400,b=[[100,2]],a=[[101,1]])
    demo.pending(self.db,self.setup,None,(100,101,1500,1500))
    demo.tapes['ABC']=[dict(t=1399,p='99',q='50',ibm=True),dict(t=1600,p='99',q='20',ibm=False),
                       dict(t=1601,p='100',q='50',ibm=True),dict(t=1701,p='99',q='30',ibm=True)]
    self.assertIsNone(demo.pending(self.db,self.setup,None,(98,99,1700,1700)))
    self.assertIsNone(demo.pending(self.db,self.setup,None,(98,99,7000,7000)))
 def test_beamx_delayed_book(self):
    self.setup['direction']='SHORT'
    demo.pending(self.db,self.setup,100,self.book)
    demo.feed.ingest(dict(symbol='ABC',topic='depth',data=[
        dict(t=2500,b=[[100,1]],a=[[101,4426147]]),
        dict(t=6900,b=[[102,1]],a=[[103,5]])]))
    tick=dict(v='42',m=False,p='102',q='1',t=4000)
    demo.feed.ingest(dict(symbol='ABC',topic='trade',data=[tick,tick]))
    demo.tapes['ABC']=[dict(t=4000,ibm=False,p='102',q='1')]
    self.assertEqual(demo.pending(self.db,self.setup,None,(102,103,7137,7262)),101)
    self.assertEqual(self.db.execute("select queued_ms,through_qty from demo_match").fetchone(),(2500,'1'))
    demo.filled(self.db,'a',7137)
    self.assertEqual(self.db.execute("select reason,source from demo_evidence").fetchone(),('filled','WS'))
 def test_late_short_trade_after_newer_print(self):
    self.setup['direction']='SHORT'
    demo.pending(self.db,self.setup,100,self.book)
    demo.books['ABC']=dict(t=1400,b=[[100,2]],a=[[101,1]])
    demo.feed.ingest(dict(symbol='ABC',topic='trade',data=[dict(v='a',m=True,p='100',q='1',t=1800)]))
    self.assertIsNone(demo.pending(self.db,self.setup,None,(102,103,1900,1900)))
    demo.tapes['ABC']=[dict(t=1600,ibm=False,p='102',q='2')]
    self.assertEqual(demo.pending(self.db,self.setup,None,(102,103,2000,2000)),101)
    self.assertEqual(self.db.execute("select through_qty,through_ms from demo_match").fetchone(),('2',1600))
 def test_same_millisecond_split_and_rest_overlap(self):
    demo.pending(self.db,self.setup,101,self.book)
    demo.books['ABC']=dict(t=1400,b=[[100,2]],a=[[101,1]])
    for n in range(2):
        demo.feed.ingest(dict(symbol='ABC',topic='trade',data=[dict(v=str(n),m=True,p='99',q='1',t=1600)]))
        demo.tapes['ABC']=[dict(t=1600,ibm=True,p='99',q='1')]
        self.assertIsNone(demo.pending(self.db,self.setup,None,(100,101,1700+n,1700+n)))
    demo.feed.prints.clear()
    self.assertEqual(demo.pending(self.db,self.setup,None,(98,99,1800,1800)),100)
    self.assertEqual(self.db.execute("select through_qty from demo_match").fetchone()[0],'2')
 def test_late_rest_never_refreshes_stale_cross(self):
    demo.pending(self.db,self.setup,101,self.book)
    demo.books['ABC']=dict(t=1400,b=[[100,2]],a=[[101,1]])
    demo.tapes['ABC']=[dict(t=1700,ibm=True,p='99',q='1')]
    self.assertIsNone(demo.pending(self.db,self.setup,None,(100,101,1800,1800)))
    demo.feed.ingest(dict(symbol='ABC',topic='trade',data=[dict(v='1',m=True,p='99',q='1',t=1700)]))
    demo.tapes['ABC'].append(dict(t=1500,ibm=True,p='99',q='1'))
    self.assertIsNone(demo.pending(self.db,self.setup,None,(100,101,1900,1900)))
    self.assertIsNone(demo.pending(self.db,self.setup,None,(98,99,6800,6800)))
    self.assertEqual(self.db.execute("select through_qty,through_ms from demo_match").fetchone(),('2',1700))
 def test_latency_and_future(self):
    from unittest.mock import patch
    with patch.dict(demo.feed.status,sample_ms=900,stream_rtt_ms=1000):
        demo.pending(self.db,self.setup,101,(100,101,1000,1125))
    demo.books['ABC']=dict(t=1600,b=[[100,2]],a=[[101,1]])
    demo.tapes['ABC']=[dict(t=1700,ibm=True,p='99',q='1')]
    self.assertIsNone(demo.pending(self.db,self.setup,None,(98,99,1800,1800)))
    demo.books['ABC']['t']=1900
    self.assertIsNone(demo.pending(self.db,self.setup,None,(98,99,1800,1800)))
    self.assertIsNone(demo.pending(self.db,self.setup,None,(98,99,2000,2000)))
    self.assertEqual(self.db.execute("select eligible_ms from demo_evidence").fetchone()[0],1625)
 def test_post_only_rejection_logged(self):
    demo.pending(self.db,self.setup,101,self.book)
    demo.books['ABC']=dict(t=1500,b=[[99,2]],a=[[100,1]])
    self.assertIsNone(demo.pending(self.db,self.setup,None,(99,100,1550,1550)))
    self.assertEqual(self.db.execute("select reason from demo_evidence").fetchone()[0],'post_only')
 def test_no_depth_reason(self):
    database.init_db()
    ledger.init_v093_schema()
    demo.pending(self.db,self.setup,101,self.book)
    demo.pending(self.db,self.setup,None,(100,101,17000,17000))
    self.db.commit()
    self.assertEqual(demo.stats()['recent'][0]['reason'],'expired without eligible depth')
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
 def test_safe_quiet_exit(self):
    from unittest.mock import patch
    book=dict(t=1000,b=[[99,1]],a=[[101,1],[102,2]])
    self.db.execute("insert into demo_exit_orders values('id',0,'ABC','LONG',102,70000)")
    demo.feed.ingest(dict(symbol='ABC',topic='depth',data=[book]))
    with patch.dict(demo.feed.status,sample_ms=73000):
        demo.observe_depth('ABC',dict(book),71000,71260)
        self.assertIsNone(demo.quiet_exit('ABC',70350,71300))
        demo.observe_depth('ABC',dict(book),74000,74260)
        self.assertIsNone(demo.eligible_depth('ABC',70350,74300))
        self.assertIsNone(demo.quiet_exit('ABC',72000,74300))
        self.assertIsNone(demo.quiet_exit('ABC',70350,81000))
        demo.stage_exits(self.db,74300)
        self.assertEqual(demo.exit_queue['id',0],(102,70000,74260,None,'verified-passive'))
        self.assertEqual(demo.books['ABC']['t'],1000)
        t=Trade('id','ABC','LONG',100,20,5)
        demo.feed.prints['ABC']=(dict(t=74200,ibm=False,p='103',q='10'),dict(t=74300,ibm=False,p='102',q='10'))
        self.assertEqual(demo.close_exit(t,1,74400,102,.5,0)[2]['liquidity'],'taker')
        demo.feed.prints['ABC']=(dict(t=74500,ibm=False,p='103',q='1'),)
        self.assertEqual(demo.close_exit(t,1,74600,102,.5,0)[2]['liquidity'],'maker')
        demo.feed.depths['ABC']=({**book,'b':[[98,1]]},)
        self.assertIsNone(demo.quiet_exit('ABC',70350,74300))
        demo.feed.depths['ABC']=(book,)
        demo.observe_depth('ABC',dict(book),75000,77000)
        self.assertIsNone(demo.quiet_exit('ABC',70350,77000))
 def test_exit_intents(self):
    database.init_db()
    ledger.init_v093_schema()
    demo.init()
    db=self.db
    db.execute("""insert into v093_trades(trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,
        initial_quantity,remaining_quantity,initial_stop,stop_loss,targets_json,status,opened_at_ms,realized_pnl)
        values('x','x','ABC','LONG',100,20,5,1,1,95,95,'[102,104]','ACTIVE',1,-0.02)""")
    self.assertEqual(list(db.execute('select idx,target from demo_exit_orders order by idx')),[(0,102),(1,104)])
    db.execute("update v093_trades set targets_json='[102,105]',target_index=1")
    self.assertEqual(list(db.execute('select idx,target from demo_exit_orders')),[(1,105)])
    db.commit()
    demo.init()
    self.assertEqual(list(db.execute('select idx,target from demo_exit_orders')),[(1,105)])
    db.execute("update v093_trades set status='STOPPED OUT'")
    self.assertFalse(list(db.execute('select * from demo_exit_orders')))
 def test_mixed_exit(self):
    for sign in [1,-1]:
        t=Trade('id','ABC','LONG' if sign==1 else 'SHORT',100,20,5)
        t.stop=t.initial_stop=100-sign*5
        t.dynamic={'barriers':[]}
        t.price_tick=Decimal('.01')
        p=100+sign*2
        t.targets=[p]
        self.db.execute("insert or replace into demo_exit_orders values('id',0,'ABC',?,?,1000)",(t.direction,p))
        demo.exit_queue.clear()
        demo.books['ABC']=dict(t=1400,b=[[99,1],[98,2]],a=[[101,1],[102,2]])
        demo.stage_exits(self.db,1500)
        demo.feed.prints['ABC']=(dict(t=1600,ibm=sign<0,p=str(p),q='2.2'),)
        quote=(p,p+1,1700,1700) if sign==1 else (p-1,p,1700,1700)
        e=ex.execute_quote(t,quote,1700)[0]
        self.assertEqual(e['liquidity'],'mixed')
        self.assertAlmostEqual(e['maker_qty'],.2)
        self.assertAlmostEqual(e['taker_qty'],.3)
        self.assertAlmostEqual(t.exit_fees,p*(.2*.0002+.3*.0008))
 def test_no_double_count(self):
    t=Trade('id','ABC','LONG',100,20,5)
    demo.exit_queue.update({('id',i):(102+i,1000,1400,None) for i in [0,1]})
    demo.feed.prints['ABC']=(dict(t=1600,ibm=False,p='104',q='1'),)
    self.assertEqual(demo.close_exit(t,1,1700,102,.5,0)[2]['liquidity'],'maker')
    self.assertEqual(demo.close_exit(t,1,1700,103,.5,1)[2]['liquidity'],'taker')
 def test_live_stop_immediate(self):
    for reason in [ex.HALF_R_REASON,ex.LOCK_REASON]:
        t=Trade('id','ABC','LONG',100,20,5)
        t.stop=100
        t.initial_stop=95
        t.stop_updates=[dict(reason=reason,timestamp=10)]
        e=ex.execute_quote(t,(99,100,20,20),20)[0]
        self.assertEqual((e['liquidity'],e['timestamp'],t.remaining_quantity),('taker',20,0))
 def test_full_account(self):
    database.init_db()
    ledger.init_v093_schema()
    for side in ['LONG','SHORT']:
        sign=1 if side=='LONG' else -1
        self.db.execute("""insert into v093_trades(trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,
          initial_quantity,remaining_quantity,initial_stop,stop_loss,targets_json,status,opened_at_ms,realized_pnl)
          values(?,?,?,?,100,20,5,1,1,?,?,?,'ACTIVE',1,-0.02)""",(side,side,'ABC',side,100-5*sign,100-5*sign,str([100+2*sign])))
        self.db.commit()
        tr=ledger._load_trade(side)
        tr.dynamic={'barriers':[]}
        tr.price_tick=Decimal('.01')
        quote=(103,104,30,30) if sign==1 else (96,97,30,30)
        events=ex.execute_quote(tr,quote,30)
        ledger._save_trade(tr,30,events)
        self.assertAlmostEqual(ledger._load_trade(side).remaining_quantity,.5)
        self.assertFalse(ex.execute_quote(tr,quote,30))
        quote=(80,81,40,40) if sign==1 else (119,120,40,40)
        events=ex.execute_quote(tr,quote,40)
        ledger._save_trade(tr,40,events)
    for i in range(2):
        metrics=demo.stats()
        self.assertAlmostEqual(metrics['gross'],-18)
        self.assertAlmostEqual(metrics['maker'],.04)
        self.assertAlmostEqual(metrics['taker'],.16)
        self.assertAlmostEqual(metrics['net'],-18.20)
        self.assertAlmostEqual(sum(ledger.account_values()),981.80)
 def test_cache(self):
    import json
    path=Path(self.dir.name)/'bars.json'
    path.write_text(json.dumps({'15m':{'ABC':[[0,1],[900000,2],[1800000,3]]}}))
    self.assertEqual(demo.cached_bars('ABC','15m',0,1800000,path),[[0,1],[900000,2]])
    self.assertIsNone(demo.cached_bars('ABC','15m',0,9000000,path))
 def test_upnl(self):
    database.init_db()
    ledger.init_v093_schema()
    self.db.execute("""insert into v093_trades(trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,initial_quantity,remaining_quantity,status,opened_at_ms)
    values('a','a','ABC','LONG',100,20,5,1,0.5,'ACTIVE',1)""")
    self.db.execute("insert into market_tickers(symbol,bid,ask,last_price,event_time_ms,updated_at_ms) values('ABC',102,103,103,1,?)",(demo.now(),))
    self.db.commit()
    row=ledger.list_v093_trades()[0]
    self.assertAlmostEqual(row['unrealized_pnl_percent'],100*(2-102*.0008)*.5/10)
 def test_chart_route(self):
    database.init_db()
    ledger.init_v093_schema()
    self.db.execute("""insert into v093_trades(trade_id,ob_id,symbol,direction,entry_price,margin_usd,leverage,initial_quantity,remaining_quantity,status,opened_at_ms)
    values('fixture','fixture','ABC','LONG',100,20,5,1,1,'ACTIVE',1)""")
    self.db.execute("insert into candles values('ABC','1h',3600000,100,102,98,101,12,1200,5)")
    self.db.commit()
    c=TestClient(app)
    self.assertEqual(c.get('/chart').status_code,200)
    self.assertEqual(c.get('/chart/chart.js').status_code,200)
    data=c.get('/api/chart/trade/fixture?interval=1h').json()
    self.assertEqual(data['state']['symbol'],'ABC')
    self.assertEqual(data['candles'][0]['close'],101.)
 def test_funding_remote_format(self):
    import json
    self.db.executescript("""create table v093_trades(trade_id,symbol,direction,initial_quantity,opened_at_ms,closed_at_ms,realized_pnl);
      insert into v093_trades values('a','ABC','SHORT',2,1,null,0);
      create table v093_trade_events(id,trade_id,event_type,timestamp_ms,details_json);""")
    async def get(path,**kwargs):
        if 'historyFundingRate' in path:return [dict(symbol='ABC',settleTime='120000',settleRate='-0.01',id='3')]
        self.assertEqual(kwargs['from'],120000)
        return {'data':[dict(time=120000,open='100')]}
    for _ in range(2):asyncio.run(demo.funding(get,'ABC',1,130000))
    self.assertEqual(self.db.execute("select sum(cash) from demo_funding").fetchone()[0],-2.)
 def test_demo_lock_not_win_or_loss(self):
    from shared_demo import demo_results, demo_half_r_exit
    for pnl in (-.5,0,.1):
        self.assertTrue(demo_half_r_exit(dict(status='STOPPED OUT',realized_pnl=pnl,
            stop_updates=[dict(reason='native_half_r_live_ob')],events=[dict(event_type='STOP_LOSS')])))
    lock=dict(trade_id='lock',status='STOPPED OUT',target_index=0,realized_pnl=1.79,
              events=[dict(event_type='STOP_LOSS',details=dict(reason=ex.LOCK_REASON))])
    for pnl in (1.79,-.25,0):
        self.assertEqual(demo_results([dict(lock,realized_pnl=pnl)],{}),(0,0,0))
    loss=dict(lock,trade_id='loss',events=[],realized_pnl=-2)
    half=dict(loss,trade_id='half')
    tp=dict(lock,trade_id='tp',events=lock['events']+[dict(event_type='TP1')])
    active=dict(tp,trade_id='active',status='ACTIVE',target_index=1)
    self.assertEqual(demo_results([lock,loss,half,tp],{'half':-2},[active]),(2,1,3))
if __name__=='__main__':unittest.main()
