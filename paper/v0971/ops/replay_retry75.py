"""One-time matched-fill import. Run offline against backed-up simulation ledgers only.
Pass original backup directory, Paper DB and Demo DB. Place audited JSON replays
in the working directory. PYTHONPATH includes app/trading and this directory.
"""
import json, sqlite3, sys, time
from pathlib import Path
from contextlib import closing
from replay_ob153 import snapshots
from entry_depth import retry

def insert(db, table, fields):
    db.execute('INSERT INTO '+table+' ('+','.join(fields)+') VALUES ('+
               ','.join('?' for k in fields)+')',tuple(fields.values()))

def restore(db, old, a, demo):
    key=a['key']
    row=dict(old.execute('SELECT * FROM v093_trades WHERE trade_id=?',(key,)).fetchone())
    ob=row['ob_id']
    setup=dict(old.execute('SELECT * FROM ob_setups WHERE ob_id=?',(ob,)).fetchone())
    start=a['start']
    activation=a['activation']
    retry_info=activation['ob_retry']
    assert row['symbol']==a['symbol'] and row['opened_at_ms']==retry_info['rejected_ms']
    assert row['direction_score']==retry_info['original_dir'] and start<setup['expires_at_ms']
    assert key in json.loads(db.execute("SELECT value FROM trading_meta WHERE key='ob153_rebuild'").fetchone()[0])['excluded']
    assert not db.execute('SELECT 1 FROM v093_trades WHERE ob_id=?',(ob,)).fetchone()
    assert not db.execute('SELECT 1 FROM ob_setups WHERE ob_id=?',(ob,)).fetchone()
    assert not db.execute("SELECT 1 FROM v093_trades WHERE symbol=? AND status='ACTIVE'",(a['symbol'],)).fetchone()
    active=a['status']=='ACTIVE'
    assert a['events'][-1]['timestamp']<=time.time_ns()//1000000
    assert all(e['timestamp']>=start for e in a['events'])
    assert abs(a['qty']-a['left']-sum(e.get('fill_quantity',0) for e in a['events']))<1e-6 or not active
    assert abs(a['net']-sum(e.get('pnl',0) for e in a['events'])+a['entry']*a['qty']*.0008)<1e-7
    if active:
        bid=db.execute('SELECT bid FROM market_tickers WHERE symbol=?',(a['symbol'],)).fetchone()[0]
        assert a['stop']<bid<a['targets'][a['idx']]
    def note(kind,ts,details):
        db.execute("INSERT INTO v093_setup_events(ob_id,event_type,timestamp_ms,details_json) VALUES(?,?,?,?)",
                   (ob,kind,ts,json.dumps(dict(details,estimated=True,replay='ob-retry-5075'))))
    for e in old.execute("SELECT * FROM v093_setup_events WHERE ob_id=? AND timestamp_ms<? ORDER BY id",(ob,row['opened_at_ms'])):
        note(e['event_type'],e['timestamp_ms'],json.loads(e['details_json']))
    note('ENTRY_REJECTED',row['opened_at_ms'],dict(reason='OB_SHALLOW_15_FAST_3M',original_dir=row['direction_score']))
    setup['native_entry_reason_at_ms']=row['opened_at_ms']
    blocked,_,info=retry(db,setup,start,{row['direction'].lower()+'_score':retry_info['current_dir']})
    assert not blocked and abs(info['depth']-retry_info['depth'])<1e-7,(blocked,info)
    funding=0.
    if demo:
        db.execute("INSERT INTO demo_orders VALUES(?,?,?,'filled')",(ob,start,a['entry']))
        db.execute("INSERT INTO demo_routes VALUES(?,?,?,?, 'taker')",(ob,start,None,a['entry']))
        db.execute("INSERT INTO demo_evidence VALUES(?,?,?,'estimated-replay','filled')",(ob,start,start))
        db.execute("INSERT INTO demo_attempts(ob_id,ts,symbol,requested,filled,fill_ms) VALUES(?,?,?,?,?,?)",
                   (ob,start,a['symbol'],a['qty'],a['qty'],start))
        for f in old.execute('SELECT * FROM demo_funding WHERE trade_id=? AND ts>?',(key,start)):
            qty=a['qty']-sum(e.get('fill_quantity',0) for e in a['events'] if e['timestamp']<f['ts'])
            cash=-qty*f['mark']*f['rate']
            insert(db,'demo_funding',dict(dict(f),qty=qty,cash=cash))
            funding+=cash
    targets=json.dumps(a['targets'])
    row.update(entry_price=a['entry'],margin_usd=activation['margin_usd'],initial_quantity=a['qty'],
               remaining_quantity=a['left'],initial_stop=activation['stop'],stop_loss=a['stop'],
               targets_json=targets,target_index=a['idx'],realized_pnl=a['net']+funding,
               status=a['status'],opened_at_ms=start,closed_at_ms=None if active else a['events'][-1]['timestamp'],
               stop_pending_since_ms=None,stop_updates_json=json.dumps(a['updates']),capacity_released=1,
               cycle_entry_price=a['entry'],cycle_pending_since_ms=None,exit_fees=a['fees'],
               btc_sma_snapshot_json=json.dumps(a['slots']))
    setup.update(entry_activated_at_ms=start,status=a['status'],initial_stop=activation['stop'],
                 stop_set_at_ms=a['updates'][-1]['timestamp'],targets_json=targets,margin_usd=row['margin_usd'],
                 native_entry_reason=None,native_entry_reason_at_ms=None,
                 native_confirmation_cursor_ms=start//900000*900000-900000)
    insert(db,'ob_setups',setup)
    insert(db,'v093_trades',row)
    db.execute("INSERT INTO dynamic_plans VALUES(?,?)",(key,json.dumps(a['policy'])))
    note('TRADE_ACTIVATED',start,dict(activation,trade_id=key,execution_quote='ESTIMATED_REPLAY',
         target_method=activation['target_details'][0]['method'],setup_direction_score=setup['direction_score']))
    for e in a['events']:
        e.update(estimated=True,replay='ob-retry-5075')
        if demo and e['type'].startswith('TP'):
            q=e['fill_quantity']
            e.update(liquidity='taker',maker_qty=0.,taker_qty=q,maker_fee=0.,taker_fee=q*e['price']*.0008)
        db.execute('INSERT INTO v093_trade_events(trade_id,event_type,timestamp_ms,price,pnl,details_json) VALUES(?,?,?,?,?,?)',
                   (key,e['type'],e['timestamp'],e.get('price'),e.get('pnl'),json.dumps(e)))
    print(row['symbol'],a['status'],row['realized_pnl'],a['left'])

def main(old_dir,paper,demo):
    handles=[]
    try:
        for mode,path in [('paper',paper),('demo',demo)]:
            db=sqlite3.connect('file:'+path+'?mode=rw',uri=True)
            handles.append(db)
            db.row_factory=sqlite3.Row
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO trading_meta VALUES(?,?)',('ob_retry_5075',str(time.time_ns()//1000000)))
            with closing(sqlite3.connect('file:'+old_dir+'/'+mode+'-verified.db?immutable=1&mode=ro',uri=True)) as old:
                old.row_factory=sqlite3.Row
                for a in json.loads(Path(mode+'75.json').read_text()):restore(db,old,a,mode=='demo')
            snapshots(db,mode=='demo')
            assert not db.execute('pragma foreign_key_check').fetchone()
            print(mode,tuple(db.execute('SELECT count(*),sum(realized_pnl) FROM v093_trades').fetchone()))
        for db in handles:db.commit()
    finally:
        for db in handles:db.close()

if __name__=='__main__':
    if not __debug__:raise RuntimeError('validation required')
    main(*sys.argv[1:])
