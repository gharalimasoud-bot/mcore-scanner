import sqlite3,sys,time,json
from pathlib import Path
from app.core import database
database.DB_PATH=Path(sys.argv[1])
import shared_demo as s

def trades():
    with database.get_db() as db:
        return [list(map(tuple,db.execute('SELECT * FROM '+x+' ORDER BY rowid'))) for x in ('v093_trades','v093_trade_events')]

before=trades()
s.ingest(force=True)
assert s.healthy(),s.info()
assert not s.ingest()
assert trades()==before
assert s.shared_list()
assert sum(sum(x.values()) for x in s.counts().values())==len(s.shared_list())
print(s.info(),len(before[0]))
with database.get_db() as db:
    db.execute('BEGIN')
    key=s.state['rows'][0]['ob_id']
    db.execute("UPDATE ob_setups SET status='ACTIVE',trade_id='hold' WHERE ob_id=?",(key,))
    s.merge(db,s.state['rows'],s.now())
    assert db.execute('SELECT status FROM ob_setups WHERE ob_id=?',(key,)).fetchone()[0]=='ACTIVE'
    db.rollback()
s.state['stamp']-=20000
assert not s.healthy()
assert s.app.router.routes[0].endpoint==s.overview
print('PASS')
import asyncio,httpx
from unittest.mock import AsyncMock
async def pool():
    api=s.ResilientAPI(s.ToobitClient())
    old=api.client
    old.get=AsyncMock(side_effect=httpx.PoolTimeout('test'))
    api.delegate.blocked_until=0
    try:await api.get('/api/v1/time')
    except httpx.PoolTimeout:pass
    else:raise AssertionError()
    assert api.client is not old and old.get.await_count==1
    api.client.get=AsyncMock(return_value=httpx.Response(200,json={'serverTime':10},request=httpx.Request('GET','https://example.org')))
    assert (await api.get('/api/v1/time'))['serverTime']==10
    await api.close()
    assert old.is_closed
asyncio.run(pool())
print('Pool recovery PASS')
