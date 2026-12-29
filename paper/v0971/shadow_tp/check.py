import worker as w
import json
assert w.summary([])[0]['wr'] is None
a=w.result(1,1,None)
b=w.result(-.2,0,w.ex.LOCK_REASON)
c=w.result(-1,0,None)
assert w.summary([(a,b),(c,a)])==[dict(net=0,hits=1,wr=50),dict(net=.8,hits=1,wr=100)]
with w.source() as db:
    if w.database.DB_PATH.name=='simulation.db':
        from app import demo
        w.demo=demo
    contracts={x['symbol']:x for x in w.httpx.get('https://api.toobit.com/api/v1/exchangeInfo',timeout=15).json()['contracts']}
    count=0
    for r in db.execute('select t.*,s.entry edge from v093_trades t join ob_setups s on t.ob_id=s.ob_id order by opened_at_ms desc limit 12'):
        act=w.activation(db,r)
        if r['symbol'] not in contracts:continue
        spec=contracts[r['symbol']]
        tick=w.price_tick(spec)
        if w.demo:w.demo.specs[r['symbol']]=w.demo.Instrument(spec)
        try:
            def select(*args,**kw):
                return w.st.choose_adaptive_targets(*args,**kw,dynamic=dict(filled=0),price_tick=tick)
            orig=w.migration.plan(r,act,r['opened_at_ms'],selector=select)['targets'][0]
            z=w.create(db,r,act,orig,tick)
            assert z.targets[0]==orig
            w.store=w.sqlite3.connect(':memory:')
            w.store.execute('create table demo_exit_orders(trade_id,idx,symbol,direction,target,posted)')
            w.stage(z)
            sign=w.ex.sign_of(z.direction)
            p=z.entry*(1-sign*.15)
            w.advance(db,r,act,z,p,p,w.now())
            assert z.status=='STOPPED OUT'
            z=w.create(db,r,act,orig,tick)
            p=orig+sign*float(tick)
            w.advance(db,r,act,z,p,p,r['opened_at_ms']+1) # stale
            assert not z.target_index
            w.now=lambda:r["opened_at_ms"]+1000
            w.advance(db,r,act,z,p,p,w.now())
            assert z.target_index>=1
            count+=1
            break
        except Exception:
            w.traceback.print_exc(limit=2)
            break
    assert count
    print("historical fixture passed",count)
