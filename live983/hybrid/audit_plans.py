"""One-shot diagnostic using Demo fill prices. Does not recreate missed signals.

Use private read-only SQLite connections and closed history. Report rounded
size feasibility at hypothetical equity values, never request account data.
"""
import json
from pathlib import Path
import sqlite3

from app.core import database
from public_check import fetch,is_crypto_usdt_contract
from router import Instrument,native,number,targets

SOURCE=Path('/opt/mcore-sim984/data/simulation.db')
REF=(15,30,50,100,250,1000)


def eligibility(spec,capital,price,side,levels,barriers,symbol):
    units,reason=spec.size(number(capital),number(price))
    if reason:return 'entry '+reason
    plans=list(targets(spec,symbol,side,units/spec.mult,levels,0,barriers))
    return str(len(plans))+'/'+str(len(levels))


def analyze(row,spec):
    setup=dict(row)
    stamp=setup['fill_stamp']
    sym=setup['symbol']
    saved=json.loads(setup['original'])
    side=setup['direction']
    px=setup['fill_px']
    sign=native.sign_of(side)
    score=native.ledger.get_evaluation_for_source(sym,stamp//native.HOUR*native.HOUR-native.HOUR)
    if not score:return dict(symbol=sym,reason='missing evaluation')
    ctx=dict(engine='C2',gap=sign*(score['long_score']-score['short_score']),profile=score.get('target_profile'))
    plan,reason=native.structural_plan(sym,native.ledger._ob_from_row(setup),px,stamp,
                                      setup['reserved'],.25,ctx,price_tick=str(spec.tick))
    if plan is None:return dict(symbol=sym,reason=reason)
    sl,prices,_=plan
    prices=[native.round_exit_price(p,sign,str(spec.tick)) for p in prices]
    return dict(symbol=sym,initial_sl_matches=sl==saved['stop'],targets_match=prices==saved['targets'],
                targets=len(prices),direction_score_matches=score[side.lower()+'_score']==saved['entry_direction_score'],
                hypothetical={n:eligibility(spec,n,px,side,saved['targets'],saved['dynamic']['barriers'],sym)
                              for n in REF})


def report():
    specs={c['symbol']:Instrument(c) for c in fetch('/api/v1/exchangeInfo')['contracts']
           if is_crypto_usdt_contract(c)}
    # All helpers call the shared get_db() function. Redirect that function's
    # SQLite dependency locally, without modifying global sqlite3.connect.
    class Source:
        Row=sqlite3.Row

        @staticmethod
        def connect(path,**kwargs):
            if path!=database.DB_PATH:raise RuntimeError('unexpected path')
            db=sqlite3.connect(SOURCE.as_uri()+'?mode=ro',uri=True,timeout=.25)
            db.execute('PRAGMA query_only=ON')
            return db

    original=database.sqlite3
    database.sqlite3=Source
    try:
        with database.get_db() as db:
            rows=db.execute("""SELECT s.*,t.entry_price AS fill_px,t.opened_at_ms AS fill_stamp,
                t.margin_usd AS reserved,e.details_json AS original
                FROM demo_routes r JOIN demo_attempts a USING(ob_id,ts) JOIN ob_setups s USING(ob_id)
                JOIN v093_trades t ON t.ob_id=r.ob_id AND t.opened_at_ms=a.fill_ms
                JOIN v093_setup_events e ON e.ob_id=t.ob_id AND e.event_type='TRADE_ACTIVATED'
                AND e.timestamp_ms=t.opened_at_ms ORDER BY r.ts DESC LIMIT 20""").fetchall()
        for row in rows:
            try:result=analyze(row,specs[row['symbol']])
            except (ArithmeticError,KeyError,ValueError,TypeError):
                result=dict(symbol=row['symbol'],reason='incomplete record or metadata')
            print(json.dumps(result,allow_nan=False))
    finally:database.sqlite3=original

if __name__=='__main__':report()
