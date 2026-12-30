import asyncio
import json
import sqlite3
from unittest.mock import patch,AsyncMock
import pytest
import account as a
import private_link as link
import private_daemon as daemon

SYM='BTC-SWAP-USDT'
FAKE='example-test-credential'
TOKEN='temporary-stream-test-token'


def test_account_api_boundary():
    reader=link.Private(FAKE,FAKE)
    with patch('private_link.KILL') as lock,patch('private_link.http.client.HTTPSConnection') as conn:
        lock.is_file.return_value=True
        lock.is_symlink.return_value=False
        for verb in ['POST','PUT','DELETE','PATCH']:
            for path in [link.ORDER,link.PLAN,link.OPEN,'/withdraw','/transfer',link.PLAN+'/update',link.KEY]:
                with pytest.raises(PermissionError):reader._request(verb,path,{})
        with pytest.raises(PermissionError):reader.get('/api/v1/futures/balance',category='USDC')
        with pytest.raises(ValueError):reader.get(link.TRADES,symbol='TBV_BTC-SWAP-TBV_USDT')
        conn.assert_not_called()
        response=conn.return_value.getresponse.return_value
        response.status=200
        response.read.return_value=json.dumps(dict(listenKey=TOKEN)).encode()
        assert reader.start_stream()==TOKEN
        reader.keepalive(TOKEN)
        assert [x.args[0] for x in conn.return_value.request.call_args_list]==['POST','PUT']
        assert all(x.args[1].split('?')[0]==link.LISTEN for x in conn.return_value.request.call_args_list)
        lock.is_file.return_value=False
        with pytest.raises(PermissionError):reader.get(link.KEY)
        with pytest.raises(PermissionError):reader.start_stream()


def test_server_error_and_no_redirects():
    reader=link.Private(FAKE,FAKE)
    with patch('private_link.check_lock'),patch('private_link.http.client.HTTPSConnection') as conn:
        response=conn.return_value.getresponse.return_value
        for code in (301,307,401,403,429,500):
            response.status=code
            with pytest.raises(ValueError):reader.get(link.KEY)
        response.status=200
        response.read.return_value=b'{"code":200,"data":[]}'
        assert reader.get(link.OPEN)==[]
        q=conn.return_value.request.call_args.args[1]
        assert 'signature=' in q and FAKE not in q
        response.read.return_value=b'{"code":400,"msg":"secret"}'
        with pytest.raises(ValueError,match='private response refused'):reader.get(link.KEY)


def test_user_messages():
    for event in link.EVENTS:
        assert link.notice(json.dumps([{'e':event}]))
        assert link.notice(json.dumps({'eventType':event}))
    assert link.notice('{"ping":42}')=={'pong':42}
    with pytest.raises(ValueError):link.notice('{"eventType":"listenKeyWillExpire"}')
    with pytest.raises(ValueError):link.listen_token('test/string?extra=true')


def test_account_session():
    async def exercise():
        m=daemon.Monitor()
        assert not m.public()['linked']
        with patch('private_link.check_lock'),patch('private_daemon.check_lock'),patch('private_daemon.KILL') as lock,patch('private_daemon.Stream') as ws:
            lock.is_file.return_value=True
            with patch('private_link.Private._request',side_effect=api):
                pong=asyncio.get_running_loop().create_future()
                pong.set_result(.01)
                stream=ws.return_value.__aenter__.return_value
                stream.ping=AsyncMock(return_value=pong)
                stream.recv=AsyncMock(side_effect=asyncio.Event().wait)
                request=dict(action='attach',key=FAKE,secret=FAKE,symbol=SYM)
                assert (await m.dispatch(request))['accepted']
                assert 'error' in await m.dispatch(request)
                for _ in range(100):
                    if m.public()['linked']:break
                    await asyncio.sleep(.01)
                assert m.public()['linked'] and m.report()['isolated5'] and m.report()['flat']
                assert not m.public()['execution']
                assert set(m.public())=={'stamp','execution','phase','linked'}
                assert all(t not in json.dumps(m.report()) for t in (FAKE,TOKEN,'user-123'))
                assert not (await m.dispatch(dict(action='drop')))['linked']
                with pytest.raises(PermissionError):await m.dispatch(dict(action='enable'))
    def api(verb,path,p):
        return {link.KEY:dict(userId='user-123',leadTradingApiKey=False,permissions=dict(
            contract=dict(accessMode='READ_WRITE'),spot=dict(accessMode='NONE'))),
            link.BAL:[dict(coin='USDT',balance='100',availableBalance='100',orderMargin=0,positionMargin=0)],
            link.POS:[],link.OPEN:[],link.ALGOS:[],link.FEES:{k:'.0004' for k in a.RATES},
            link.LEV:[dict(symbolId=SYM,marginType='ISOLATED',leverage=5)],
            link.TRADES:[],link.LISTEN:dict(listenKey=TOKEN)}[path]
    asyncio.run(exercise())


def test_ambiguous_transactions():
    reader=link.Private(FAKE,FAKE)
    with patch.object(reader,'get',return_value=[{}]*1000):
        with pytest.raises(ValueError):reader.fills(SYM,1)
    with patch.object(reader,'get',return_value={'clientOrderId':'bad'}):
        with pytest.raises(ValueError):reader.order('abc')


def test_real_transport_is_sealed():
    from execution import Transport
    rw=Transport(link.Private(FAKE,FAKE))
    with patch('execution.KILL') as lock,patch('execution.http.client.HTTPSConnection') as net,patch('execution.encode') as sign:
        for exists in (True,False):
            lock.exists.return_value=exists
            for method in ('POST','DELETE','PUT'):
                for path in (link.ORDER,link.PLAN,link.PLAN+'/update','/transfer','/withdraw'):
                    with pytest.raises(PermissionError):rw.send((method,path,{}))
        net.assert_not_called()
        sign.assert_not_called()


def test_fill_recovery(tmp_path):
    from execution import Exchange,Unresolved
    from test_hybrid import C,R,I,S,B,BOOK,entry,cid,SPEC
    from unittest.mock import Mock
    reader=Mock()
    path=tmp_path/'live.db'
    db=sqlite3.connect(path)
    ex=Exchange(db,reader)
    request=ex.j.plan('one',entry(S,BOOK,1000,C,B,R,I,[]))
    ex.track('one',SPEC.mult,1000)
    with pytest.raises(PermissionError):ex.submit('one',request)
    assert db.execute('SELECT count(*) FROM sent').fetchone()[0]==0
    q=request[2]['quantity']
    receipt=dict(clientOrderId=cid('one'),orderId='123',symbol='ABC-SWAP-USDT',
        side='BUY',positionSide='LONG',origQty=q,executedQty=q,status='FILLED')
    reader.order.return_value=receipt
    reader.fills.return_value=[]
    with pytest.raises(Unresolved):ex.sync_order('one')
    assert ex.session.blocked
    db.close()
    db=sqlite3.connect(path)
    ex=Exchange(db,reader)
    reader.fills.return_value=[dict(receipt,id='1',qty=q,isMaker=True,price='10.04',commissionAsset='USDT',
                                    commission='.005',realizedPnl=0)]
    pos=dict(symbol='ABC-SWAP-USDT',side='LONG',position=q,available=q)
    stop=dict(symbol='ABC-SWAP-USDT',side='SELL',positionSide='LONG',status='ORDER_NEW',origQty=q,
        stopPrice=request[2]['stopLoss'],type='STOP_PROFIT_LOSS_MARKET',stopType='FIXED_STOP',stopOrderType='STOP_LOSS',
        triggerBy='CONTRACT_PRICE',orderId='11',clientOrderId='aa')
    reader.snapshot.return_value=B,[pos],[],[stop]
    assert not ex.recover(stream_ok=False)
    assert not ex.recover(stream_ok=True)
    ex.bind_protection('ABC-SWAP-USDT','LONG',q,q,stop['stopPrice'],[stop])
    assert ex.recover(stream_ok=True)
    assert ex.entry_cost('one')['fees']==a.number('.005')
    ex.sync_order('one')
    assert ex.j.totals()[0]==a.number('.005')
    reader.snapshot.return_value=B,[pos],[],[dict(stop,orderId='22')]
    with pytest.raises(Unresolved):ex.recover(stream_ok=True)
    assert ex.session.blocked
    reader.order.return_value=dict(receipt,orderId='321')
    with pytest.raises(Unresolved):ex.sync_order('one')
    db.close()


def test_live_quotes():
    from venue import quotes
    row=dict(s=SYM,E=10000,b='100',a='101')
    def read(data):
        return list(quotes(dict(topic='bookTicker',data=data),{SYM},10001))
    assert read(row)==read([row])==[(SYM,(100,101,10000,10001))]
    assert not read([])
    for x in (dict(E=1),dict(s='ETH-SWAP-USDT'),dict(a='nan'),dict(E=11000),dict(b='102')):
        assert read(dict(row,**x))==[]


def test_private_projection():
    from test_hybrid import MockAccount,S,C,BOOK,I,B
    from locked_plan import preview
    class TestAccount(MockAccount):
        def snapshot(self):return B,[],[],[]
    packet=dict(signal=S,contract=C,book=BOOK,slots=I,tag='ob',targets=[11,12,13],barriers=[],spec_stamp=1000)
    with patch('locked_plan.ms',return_value=1000),patch('execution.http.client.HTTPSConnection') as net:
        assert preview(TestAccount(),packet)=='locked'
        with pytest.raises(ValueError):preview(TestAccount(),dict(packet,spec_stamp=1001))
        with pytest.raises(ValueError):preview(TestAccount(),dict(packet,targets=[11,12,13,14,15,16]))
        net.assert_not_called()


def test_public_status_excludes_private(tmp_path):
    import live_data as data
    path=tmp_path/'health'
    with patch.object(data,'PRIVATE',path),patch.object(data,'ms',return_value=50000):
        for age,ok,expected in [(100,False,True),(15001,False,False),(1,True,False)]:
            path.write_text(json.dumps(dict(stamp=50000-age,phase='online',linked=True,execution=ok,credential='abc')))
            out=data.links()
            assert out['account_link']==expected and 'credential' not in out


def test_full_receipts_with_actual_fees():
    from test_hybrid import C,R,I,S,B,BOOK,entry,cid,SPEC
    from lifecycle import Cycle
    from unittest.mock import Mock
    from router import close_spec
    reader=Mock()
    c=Cycle(sqlite3.connect(':memory:'),reader,None)
    reader.snapshot.return_value=B,[],[],[]
    assert c.recover(True)
    request=c.venue.j.plan('one',entry(S,BOOK,1000,C,B,R,I,[]))
    c.venue.track('one',SPEC.mult,1000)
    with pytest.raises(PermissionError):c.venue.submit('one',request)
    q=request[2]['quantity']
    first=dict(clientOrderId=cid('one'),orderId='123',symbol='ABC-SWAP-USDT',
        side='BUY',positionSide='LONG',origQty=q,executedQty=q,status='FILLED')
    reader.order.return_value=first
    reader.fills.return_value=[dict(first,id='1',qty=q,isMaker=True,price='10.04',commissionAsset='USDT',
                                    commission='.005',realizedPnl=0)]
    pos=dict(symbol='ABC-SWAP-USDT',side='LONG',position=q,available=q,avgPrice='10.04')
    stop=dict(symbol='ABC-SWAP-USDT',side='SELL',positionSide='LONG',status='ORDER_NEW',origQty=q,
        stopPrice=request[2]['stopLoss'],type='STOP_PROFIT_LOSS_MARKET',stopType='FIXED_STOP',stopOrderType='STOP_LOSS',
        triggerBy='CONTRACT_PRICE',orderId='11',clientOrderId='aa')
    reader.snapshot.return_value=B,[pos],[],[stop]
    confirmed,actions=c.verify_entry('one')
    assert not actions and confirmed['contracts']==24
    trade=c.projection(dict(key='one',signal=S),confirmed,
        dict(stop=9.7,targets=[11,12,13],context=dict(dynamic=dict(barriers=[]))),SPEC.tick)
    assert trade.realized_pnl==-.005 and trade.initial_quantity==2.4
    command=c.venue.j.plan('close',dict(close_spec(pos['symbol'],'LONG',12,q),type='LIMIT',price='11',timeInForce='POST_ONLY'))
    c.venue.track('close',SPEC.mult,1100)
    second=dict(first,clientOrderId=cid('close'),orderId='124',origQty='12',executedQty='12',side='SELL')
    reader.order.return_value=second
    reader.fills.return_value=[dict(second,id='2',qty='12',isMaker=True,price='11',commissionAsset='USDT',
                                    commission='.003',realizedPnl='1.152')]
    reader.snapshot.return_value=B,[dict(pos,position=12,available=12)],[],[stop]
    for _ in range(2):
        change=c.confirm_exit(trade,'close',SPEC,stop,new_stop='10.06')
        assert change[2]['quantity']=='12' and change[2]['stopPrice']=='10.06'
        assert trade.remaining_quantity==1.2 and trade.realized_pnl==pytest.approx(1.144)
    assert c.venue.j.totals()[2]==a.number('1.144')


def test_demo_cannot_move_rejection_cursor_after_crossing():
    from live_data import candidate
    from router import native,cid
    from unittest.mock import Mock
    row=dict(symbol=SYM,tag=cid('x'),direction='LONG',book=[10,10.05,1000,1000],
             previous=[9.8,9.9,990,990],px='10.04',reason_at_watch=None,cursor_at_watch=-900000)
    setup=dict(symbol=SYM,ob_id='x',direction='LONG',status=native.PENDING,
               ob_low=9,ob_high=9.9,entry=9.9,expires_at_ms=90000,retest_confirmed_at_ms=900,
               native_confirmation_cursor_ms=-900000,native_entry_reason_at_ms=999)
    db=Mock()
    db.execute.return_value.fetchone.return_value=None
    with patch('admission.hourly_validity',return_value=None),patch('admission.preview',side_effect=ValueError('C2_PATH_BLOCKED_SWING_1H')):
        with pytest.raises(ValueError,match='C2_PATH_BLOCKED_SWING_1H'):
            candidate(db,row,setup,'.01',1000)
        with pytest.raises(ValueError,match='CONFIRMATION_CHANGED'):
            candidate(db,dict(row,cursor_at_watch=0),setup,'.01',1000)
        with pytest.raises(ValueError,match='crossing expired'):
            candidate(db,dict(row,reason_at_watch=991),setup,'.01',1000)
    assert setup['native_entry_reason_at_ms']==999


def test_live_uses_common_source_without_stale_fallback(tmp_path):
    import live_data as data
    path=tmp_path/'signals.json'
    row=dict(status='WAITING_1M_RETEST',retest_confirmed_at_ms=900,native_confirmation_cursor_ms=1,
             expires_at_ms=50000)
    path.write_text(json.dumps(dict(stamp=1000,rows=[row,dict(row,retest_confirmed_at_ms=None),dict(row,grace_until=1001)])))
    with patch.object(data,'SHARED',path):
        assert data.shared_signals(1001)==[row]
        with pytest.raises(ValueError):data.shared_signals(16000)
        with pytest.raises(ValueError):data.shared_signals(999)

def test_tp_delayed_receipt_never_converts_unconfirmed_volume():
    from test_hybrid import SPEC,SYM as symbol,cid
    from router import close_spec,tp_remainder
    from execution import Exchange,Unresolved
    import sqlite3
    from unittest.mock import Mock
    reader=Mock()
    db=sqlite3.connect(':memory:')
    ex=Exchange(db,reader)
    key='late-tp'
    ex.j.plan(key,dict(close_spec(symbol,'LONG',12,24),type='LIMIT',price='11',timeInForce='POST_ONLY'))
    ex.track(key,SPEC.mult,1000)
    row=dict(clientOrderId=cid(key),orderId='124',symbol=symbol,side='SELL',positionSide='LONG',
             origQty='12',executedQty='5',status='CANCELED')
    reader.order.return_value=row
    reader.fills.return_value=[]
    with pytest.raises(Unresolved):ex.sync_order(key)
    with pytest.raises(ValueError):tp_remainder(ex.j,key,24)
    reader.fills.return_value=[dict(row,id='7',qty=5,price='11',isMaker=True,
                              commissionAsset='USDT',commission='.002',realizedPnl='1')]
    for _ in range(2):ex.sync_order(key)
    assert ex.j.exit_cost(key)['maker_fee']==a.number('.002')
    assert tp_remainder(ex.j,key,24)[2]['quantity']=='7'
    assert db.execute('select count(*) from sent').fetchone()[0]==0
