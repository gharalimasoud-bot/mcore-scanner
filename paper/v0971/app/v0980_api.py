"""Paper-only v0.980 application. One ASGI worker is mandatory."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path

from fastapi import FastAPI, Request, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from app.trading.v0980_runtime import Runtime, MODELS, TFS, now_ms
from app.trading.v0980_store import Store

BASE=Path(__file__).resolve().parent

@asynccontextmanager
async def lifespan(app):
    directory=Path(os.environ["MCORE0980_DATA"])
    markets=json.loads(Path(os.environ["MCORE0980_MARKETS"]).read_text())
    risk=float(os.environ["MCORE0980_RISK"])
    store=Store(directory/"paper.db")
    engine=Runtime(store,markets,risk,os.getenv("MCORE0980_ADMISSION","0")=="1")
    app.state.engine=engine
    task=asyncio.create_task(engine.run())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        store.db.close()

app=FastAPI(title="M-CORE v0.980",version="0.980",lifespan=lifespan)

def engine(request):
    return request.app.state.engine

@app.get("/")
async def home():
    return FileResponse(BASE/"web"/"v0980.html")

@app.get("/api/health")
async def health(request:Request):
    r=engine(request)
    r.store.db.execute("SELECT 1")
    return {"status":"OK","version":"0.980","paper_only":True,"real_orders":False}

@app.get("/api/engine/status")
async def status(request:Request):
    view=engine(request).view()
    return {k:v for k,v in view.items() if k not in ("accounts","signals","active","watchlist")}

@app.get("/api/v0980/state")
async def state(request:Request):
    return engine(request).view()

@app.get("/api/v0980/history")
async def history(request:Request,model:str="Main",page:int=Query(1,ge=1)):
    if model not in MODELS:
        raise HTTPException(400,"Unknown model")
    r=engine(request)
    total=r.store.db.execute("SELECT COUNT(*) FROM trades WHERE model=? AND closed_at IS NOT NULL",(model,)).fetchone()[0]
    from app.trading.v0980_store import restore_position
    rows=r.store.db.execute("SELECT * FROM trades WHERE model=? AND closed_at IS NOT NULL ORDER BY closed_at DESC LIMIT 50 OFFSET ?",
        (model,(page-1)*50))
    return {"total":total,"page":page,"rows":[r.trade_view(x["id"],model,x["symbol"],
        restore_position(json.loads(x["payload"])),x["closed_at"],x["mark"],now_ms()) for x in rows]}

@app.get("/api/v0980/snapshots")
async def snapshots(request:Request,model:str="Main"):
    if model not in MODELS:
        raise HTTPException(400,"Unknown model")
    return engine(request).store.snapshots(model)

@app.get("/api/v0980/candles")
async def candles(request:Request,symbol:str,interval:str="1h"):
    r=engine(request)
    if symbol not in r.market_set or interval not in TFS:
        raise HTTPException(400,"Unknown market or timeframe")
    from dataclasses import asdict
    return {"symbol":symbol,"interval":interval,"candles":[asdict(c) for c in r.rows.get((symbol,interval),[])]}

@app.get("/api/v0980/stream")
async def stream(request:Request):
    async def frames():
        while not await request.is_disconnected():
            yield "data: "+json.dumps(engine(request).view(),separators=(",",":"),allow_nan=False)+"\n\n"
            await asyncio.sleep(.5)
    return StreamingResponse(frames(),media_type="text/event-stream",
        headers={"X-Accel-Buffering":"no","Cache-Control":"no-store"})

