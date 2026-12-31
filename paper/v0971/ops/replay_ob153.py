"""Offline, one-shot matched-fill rebuild. Requires verified backups and stopped writers."""
import json, sqlite3, sys, time
from entry_depth import check

def snapshots(db, demo):
    history=[]
    for t in db.execute('select * from v093_trades'):
        key=t['trade_id']
        flows=[]
        for ts,pnl,details in db.execute('select timestamp_ms,pnl,details_json from v093_trade_events where trade_id=? and pnl is not null order by id',(key,)):
            flows.append((ts,pnl,json.loads(details).get('closed_quantity')))
        if demo:
            flows.extend((ts,cash,None) for ts,cash in db.execute('select ts,cash from demo_funding where trade_id=?',(key,)))
        history.append((t,t['realized_pnl']-sum(f[1] for f in flows),flows))
    hours=list(db.execute('select timestamp_ms,initial_equity_usd from v093_equity_snapshots order by timestamp_ms'))
    for hour,initial in hours:
        last=hour==hours[-1][0]
        stamp=hour+3600000
        real=unreal=0.
        for t,fee,flows in history:
            if t['opened_at_ms']>=stamp:continue
            if last or (t['closed_at_ms'] and t['closed_at_ms']<stamp):
                real+=t['realized_pnl']
                if t['status']!='ACTIVE':continue
                qty=t['remaining_quantity']
            else:
                qty=t['initial_quantity']
                real+=fee
                for ts,pnl,closed in flows:
                    if ts<stamp:
                        real+=pnl
                        if closed is not None:qty=t['initial_quantity']-closed
            sign=1 if t['direction']=='LONG' else -1
            if last:
                quote=db.execute('select bid,ask from market_tickers where symbol=?',(t['symbol'],)).fetchone()
                price=quote[int(sign<0)]
            else:
                price=db.execute("select close from candles where symbol=? and interval='15m' and timestamp=?",(t['symbol'],stamp-900000)).fetchone()[0]
            unreal+=qty*(sign*(price-t['entry_price'])-.0008*price)
        db.execute('update v093_equity_snapshots set equity_usd=?,realized_pnl_usd=?,unrealized_pnl_usd=?,change_percent=? where timestamp_ms=?',
                   (initial+real+unreal,real,unreal,100*(real+unreal)/initial,hour))
    db.execute("insert or replace into trading_meta values ('reconstructed_equity_through_ms',?)",(str(hours[-1][0]-3600000),))

def rebuild(db,mode,expected):
    db.row_factory=sqlite3.Row
    demo=mode=='demo'
    db.execute('begin immediate')
    if db.execute("select 1 from trading_meta where key='ob153_rebuild'").fetchone():raise ValueError('Already rebuilt')
    rows=list(db.execute('select t.*,o.ob_high,o.ob_low,o.retest_confirmed_at_ms from v093_trades t left join ob_setups o using(ob_id)'))
    skip=[]
    for t in rows:
        reason=check(db,t,t['opened_at_ms'])
        if reason=='OB_SHALLOW_15_FAST_3M':skip.append(t)
        elif reason:raise ValueError(reason)
    ids={x['trade_id'] for x in skip}
    if ids!=expected:raise ValueError('Shadow mismatch')
    for t in skip:
        key,ob=t['trade_id'],t['ob_id']
        if demo:
            for table in ['demo_match','demo_seen_prints']:
                db.execute('delete from '+table+' where attempt in (select rowid from demo_attempts where ob_id=?)',(ob,))
            for table in ['demo_orders','demo_attempts','demo_routes','demo_evidence']:
                db.execute('delete from '+table+' where ob_id=?',(ob,))
            for table in ['demo_funding','demo_exit_orders']:
                db.execute('delete from '+table+' where trade_id=?',(key,))
        for table in ['v093_trade_events','dynamic_plans','counterfactual_entry_plans','v093_trades']:
            if demo and table=='counterfactual_entry_plans':continue
            db.execute('delete from '+table+' where trade_id=?',(key,))
        db.execute("delete from v093_setup_events where ob_id=? and event_type in ('TRADE_ACTIVATED','DYNAMIC_TARGETS_UPDATED')",(ob,))
        db.execute("insert into v093_setup_events(ob_id,event_type,timestamp_ms,details_json) values(?,'ENTRY_REJECTED',?,?)",
                   (ob,t['opened_at_ms'],json.dumps(dict(reason='OB_SHALLOW_15_FAST_3M',reconstructed=True))))
        db.execute('insert or ignore into native_retired_ob values (?)',(ob,))
        db.execute("update ob_setups set status='EXPIRED',trade_id=NULL,entry_activated_at_ms=NULL,native_entry_reason='OB_SHALLOW_15_FAST_3M',native_entry_reason_at_ms=? where ob_id=?",(t['opened_at_ms'],ob))
    snapshots(db,demo)
    actual=db.execute('select count(*),sum(realized_pnl) from v093_trades').fetchone()
    if actual[0]!=len(rows)-len(ids) or db.execute('pragma foreign_key_check').fetchone():raise ValueError('ledger')
    db.execute("insert into trading_meta values('ob153_rebuild',?)",(json.dumps(dict(time_ms=time.time_ns()//1000000,excluded=sorted(ids))),))
    print(mode,len(rows),len(ids),tuple(actual),[x['symbol'] for x in skip if x['status']=='ACTIVE'],flush=True)

if __name__=='__main__':
    handles=[]
    try:
        for mode,path in zip(('paper','demo'),sys.argv[1:],strict=True):
            shadow=sqlite3.connect('file:/var/lib/mcore-shadow-entry/'+mode+'.db?mode=ro',uri=True)
            expected={x[0] for x in shadow.execute("select id from decisions where decision='skip'")}
            db=sqlite3.connect('file:'+path+'?mode=rw',uri=True)
            handles.append(db)
            rebuild(db,mode,expected)
        for db in handles:db.commit()
    finally:
        for db in handles:db.close()
