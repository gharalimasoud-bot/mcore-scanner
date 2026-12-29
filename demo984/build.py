"""Generate an isolated application tree; never edit Paper's modules or database."""
import shutil,sys
from pathlib import Path
src=Path(__file__).resolve().parent
base=src.parent/'paper'/'v0971'/'app'
out=Path(sys.argv[1]).resolve()
out.mkdir(parents=True,exist_ok=False)
app=out/'app'
shutil.copytree(base,app,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
def edit(name,*pairs):
    f=app/name
    s=f.read_text()
    for before,after in pairs:
        if s.count(before)!=1: raise RuntimeError((name,before))
        s=s.replace(before,after)
    f.write_text(s)
shutil.copy(src/'maker_feed.py',app/'maker_feed.py')
shutil.copy(src/'simulator.py',app/'demo.py')
(app/'trading/demo_sizing.py').write_text((src.parent/'live983/sizing.py').read_text().split('    def exits(')[0].replace('from parity import partial',''))
edit('core/database.py',('DB_PATH = DATA_DIR / ("mcore-v0980-native.db" if NATIVE else "mcore-v0971.db")','DB_PATH = DATA_DIR / "simulation.db"'))
edit('main.py',('    init_v093_schema()', '''    init_v093_schema()
    demo.init()
    app.state.maker_stream=asyncio.create_task(demo.feed.stream())
    app.state.simulator=asyncio.create_task(demo.run())'''),
('    ledger.history_listener = None','''    app.state.simulator.cancel()
    app.state.maker_stream.cancel()
    await asyncio.gather(app.state.simulator,app.state.maker_stream,return_exceptions=True)
    ledger.history_listener = None'''),
('@app.on_event("startup")','''from app import demo
@app.get("/api/demo-shadow")
def shadow_summary():
    import json,time
    try:
        with open("/var/lib/mcore-shadow984/summary.json") as f:
            report=json.load(f)
        report["stale"]=time.time()*1000-report["updated"]>20000
        return report
    except (OSError,ValueError,KeyError):
        return {"stale":True}

@app.get("/api/demo-costs")
def costs():
    return demo.stats()

@app.on_event("startup")'''))
edit('trading/native_execution.py',
('    ledger._record_setup_event(setup["ob_id"],"ENTRY_REJECTED",stamp,','''    db.execute("UPDATE demo_orders SET state=? WHERE ob_id=? AND state='candidate'",
               ('rejected: '+reason,setup['ob_id']))
    ledger._record_setup_event(setup["ob_id"],"ENTRY_REJECTED",stamp,'''),
('            if last is not None and book[2]<=last:', '            trade.exit_watermark=last or 0\n            if last is not None and book[2]<=last:'),
('import uuid','import uuid\nfrom app import demo'),
('            if price is None and (lab or not directional_exit(setup, prior, book)):', '''            # Continue a previously admitted order without requiring a second crossing.
            working = db.execute("SELECT 1 FROM demo_orders WHERE ob_id=? AND state='pending'",(setup['ob_id'],)).fetchone()
            if working:
                if not connected() or not entry_enabled or not quote_valid(book,clock) or not valid_symbol(symbol) or (eligible_symbols is not None and symbol not in eligible_symbols):
                    db.execute("UPDATE demo_orders SET state='offline' WHERE ob_id=?",(setup['ob_id'],))
                    continue
                price=demo.hybrid(db,setup,None,book)
                if price is None:
                    continue
            elif price is None and (lab or not directional_exit(setup, prior, book)):'''),
('            if _activate(db,setup,price,book,clock,risk_fraction,live=live,price_tick=tick,','''            if not working:
                if _activate(db,setup,price,book,clock,risk_fraction,live=live,price_tick=tick,
                             connected=lambda: connected() and valid_symbol(symbol),preview=True):
                    price=demo.hybrid(db,setup,price,book)
                    if price is None:continue
                else:continue
            if _activate(db,setup,price,book,clock,risk_fraction,live=live,price_tick=tick,'''),
('connected=lambda: True,observations=None,price_tick=None):','connected=lambda: True,observations=None,price_tick=None,preview=False):'),
('    margin=equity*MARGIN_FRACTION','''    margin=equity*MARGIN_FRACTION if preview else demo.size(setup["symbol"],price,equity,db,setup["ob_id"])
    if margin is None:
        return _entry_reject(db,setup,"DEMO_LOT_OR_SPEC",stamp)'''),
('    trade.realized_pnl=-price*trade.initial_quantity*FEE_RATE','''    trade.realized_pnl=-price*trade.initial_quantity*(FEE_RATE if preview else demo.entry_rate(db,setup["ob_id"]))'''),
('    db.execute("""INSERT INTO v093_trades(trade_id,ob_id,symbol,direction,entry_price,','''    if preview:
        return True
    demo.filled(db,setup["ob_id"],stamp)
    db.execute("""INSERT INTO v093_trades(trade_id,ob_id,symbol,direction,entry_price,'''),
('"execution_quote":"ASK" if sign==1 else "BID"','"execution_quote":"SIMULATED_TAKER" if demo.entry_rate(db,setup["ob_id"])==demo.TAKER else "SIMULATED_RESTING_LIMIT"'),
('        pnl=trade._close_fraction(1,price)','''        pnl,price,execution=demo.close_exit(trade,sign,stamp,price,1)'''),
('"pnl":pnl,"net_pnl":trade.realized_pnl','"pnl":pnl,"net_pnl":trade.realized_pnl,**execution'),

('        pnl=trade._close_fraction(fraction,price)','''        fill=round_exit_price(trade.targets[i],sign,tick)
        fraction=demo.split(trade.symbol,before,fraction)
        if not fraction:break
        pnl,fill,execution=demo.close_exit(trade,sign,stamp,fill,fraction,i)'''),
('"type":f"TP{i+1}","timestamp":stamp,"price":price','"type":f"TP{i+1}","timestamp":stamp,"price":fill,**execution'))
edit('strategy/ob_hybrid.py',('def _close_fraction(self, fraction: float, price: float)','def _close_fraction(self, fraction: float, price: float, fee_rate=FEE_RATE)'),('fee = price * qty * FEE_RATE','fee = price * qty * fee_rate'))
edit('trading/v093_service.py',
('query = """SELECT t.*,s.score AS ob_score,s.score_json AS ob_score_json,','query = """SELECT t.*, (select route from demo_routes r where r.ob_id=t.ob_id order by ts desc limit 1) as demo_route, (select coalesce(sum(cash),0) from demo_funding where trade_id=t.trade_id) as funding_cash,s.score AS ob_score,s.score_json AS ob_score_json,'),
('d["fee_status"] = "PAPER FILLS"','d["fee_status"] = "SIMULATED VIP 0"'),('d["entry_fee"] = d["entry_price"] * d["initial_quantity"] * FEE_RATE','from app.demo import MAKER,TAKER\n        d["entry_fee"] = d["entry_price"] * d["initial_quantity"] * (TAKER if d["demo_route"]=="taker" else MAKER)'),
('d["gross_realized_pnl"] = d["realized_pnl"] + d["total_fees"]','''d["gross_realized_pnl"] = d["realized_pnl"] + d["total_fees"] - d["funding_cash"]'''))
(app/'trading/strategy_release.txt').write_text('v0.984 Demo · Before TP1: 0.5R live OB, 1.25R locks net +0.5R · Live stop after TP1 · Swing entry veto: external 1H/4H · Projected first · Structural 75/70/80\n')
def header(s,demo):
    options='<option value="/">Paper</option><option value="/demo/">Demo</option>'
    selected='/demo/' if demo else '/'
    options=options.replace('value="'+selected+'"','selected value="'+selected+'"')
    widget=('<div class="mode984"><select aria-label="Portfolio mode" id="mode984" '
            'onchange="location.assign(this.value)">'+options+'</select><div id="apiStatus" class="status">Connecting…</div></div>')
    return s.replace('<div id="apiStatus" class="status">Connecting…</div>',widget).replace('</head>',"""<style>
    .mode984{display:flex;align-items:center;gap:12px;min-width:0}
    #mode984{font:600 14px system-ui;color:#e5f4ff;background:#172634;border:1px solid #496176;border-radius:8px;padding:7px 10px;cursor:pointer}
    .mode984 .status{white-space:normal;overflow-wrap:anywhere}
    @media(max-width:850px){header{flex-wrap:wrap;gap:6px}.mode984{width:100%;gap:10px}.mode984 .status{font-size:11px}}
    #cost984{background:#102927;color:#98efce;padding:9px 16px;font-size:12px;line-height:1.55}
    </style></head>""").replace('<button data-page="toobitDemo">Toobit Demo</button>','')
page=app/'web/index.html'
(out/'paper.html').write_text(header(page.read_text(),False))
s=header(page.read_text(),True).replace('<button data-page="live983">LIVE</button>','')
s=s.replace('</header>','''</header><div id="cost984" role="status">DEMO · Simulated only · 1,000 USDT</div>
<details style="padding:6px 16px"><summary id="makerTitle">Hybrid attempts</summary>
<pre id="makerList" style="overflow:auto;line-height:1.55"></pre></details>
<script>
async function demoStats984(){
 const banner=document.getElementById("cost984");
 const title="DEMO · Hybrid · 1,000 USDT start · No real orders · Estimated fees (VIP 0) 0.02% / 0.08%";
 try{
  const res=await fetch("/api/demo-costs",{cache:"no-store",signal:AbortSignal.timeout(6000)});
  if(!res.ok)throw Error();
  const d=await res.json();
  document.getElementById("makerTitle").textContent="Hybrid attempts · Last 20 · "+d.stream_symbols+" streaming markets";
  document.getElementById("makerList").textContent=["Local time | Market | Limit | Eligible / queued (ms) | Depth | Result",
    ...d.recent.map(r=>[new Date(r.ts).toLocaleString(),r.symbol,r.limit_price??"—",(r.delay??"—")+" / "+(r.queued??"—"),r.source??"—",r.reason].join(" | "))].join("\\n");
  const value=(v,n=4)=>v==null?"—":Number(v).toFixed(n);
  banner.textContent=[title,"Realized gross "+value(d.gross),"Realized net "+value(d.net),"Maker fees "+value(d.maker),"Taker fees "+value(d.taker),
    "Funding paid "+value(d.paid),"Received "+value(d.received),"Net funding "+value(d.funding),"Depth slippage "+value(d.slippage)+" USDT",
    "Unknown depth "+d.missing,"Filled attempts "+value(d.fill_rate,1)+"%","Missed "+d.missed,"Pending "+d.pending,"Partial "+d.partials,
    "Measured feed lag "+value(d.feed_lag_ms,0)+" ms","Depth RTT "+value(d.rtt_ms,0)+" ms","Simulated fill delay "+value(d.mean_fill_ms,0)+" ms",
    "Snapshot max DD "+value(d.drawdown,2)+"%","Estimated fills and settlement marks"+((d.incomplete||d.stale)?" · Incomplete market data":"")].join(" · ");
 }catch{banner.textContent=title+" · Metrics unavailable"}
}
demoStats984();setInterval(demoStats984,10000);
</script>''').replace('v0.982 · OB HYBRID','v0.984 DEMO · OB HYBRID')
page.write_text(s.replace('</header>','</header>'+(src/"shadow.html").read_text()))
for file in [page,app/'web/chart.js',app/'web/chart.html']:
    text=file.read_text()
    for path in ['/api/','/chart','/live983-status.json']:
        for quote in (chr(34),chr(39),chr(96)):
            text=text.replace(quote+path,quote+'/demo'+path)
    file.write_text(text)
# Keep the demo ledger independent of Paper and disable mirrored live controls.
edit('trading/strategy_markers.py',('        if row:\n            previous = json.loads(row[0])','        if row or current.get("release"):\n            previous = json.loads(row[0]) if row else {}'))
edit('web/index.html',('</head>','<style>[data-close]{display:none!important}</style></head>'))
edit('main.py',('M-CORE v0.982','M-CORE v0.984 Demo'),
     ('100*pnl/row["margin_usd"] if pnl is not None and row["margin_usd"]','100*pnl/row["remaining_margin_usd"] if pnl is not None and row["remaining_margin_usd"]'))
edit('trading/v093_service.py',('v0.982-native-main','v0.984-demo'),
     ('be = entry * (sign + FEE_RATE)', 'from app.demo import MAKER\n    be = entry * (sign + MAKER)'),
     ('100 * d["unrealized_pnl"] / d["margin_usd"] if d["margin_usd"]','100 * d["unrealized_pnl"] / d["remaining_margin_usd"] if d["remaining_margin_usd"]'),
     ('                ticker = db.execute("SELECT last_price,event_time_ms FROM market_tickers WHERE symbol=? AND price_received_at_ms>=?', '                ticker = db.execute("SELECT bid,ask,updated_at_ms AS event_time_ms FROM market_tickers WHERE symbol=? AND updated_at_ms>=?'),
     ('            d["current_price"] = float(ticker["last_price"]) if ticker and ticker["last_price"] else (float(latest["close"]) if latest else None)', '            d["current_price"] = ticker["bid" if d["direction"]=="LONG" else "ask"] if ticker else None'),
     ('(d["current_price"] - d["entry_price"]) * sign * d["remaining_quantity"]','((d["current_price"] - d["entry_price"]) * sign - d["current_price"]*FEE_RATE) * d["remaining_quantity"]'))
f=app/'trading/native_execution.py'
f.write_text(f.read_text().replace('trade.entry*(sign+FEE_RATE)/(sign-FEE_RATE)','trade.entry*(sign+getattr(trade,"entry_rate",demo.MAKER))/(sign-FEE_RATE)'))
edit('trading/v093_service.py',('        effective = db.execute','        from app.demo import entry_rate\n        rate=entry_rate(db,row["ob_id"])\n        effective = db.execute'),('    return trade\n\n\ndef native_capacity_released','    trade.entry_rate=rate\n    return trade\n\n\ndef native_capacity_released'))
edit('web/chart.html',('href="/"','href="/demo/"'))
edit('web/index.html',('["v0.982-native-main",','["v0.984-demo","v0.982-native-main",'),
     ('"v0.982-native-main":','"v0.984-demo":"M-CORE v0.984 Demo", "v0.982-native-main":'),
     ('<title>M-CORE v0.982</title>','<title>M-CORE v0.984 Demo</title>'))
# Reuse actual closed candles without exposing either account to the other.
edit('exchange/toobit.py',('min_interval = 1.0 / 40.0','min_interval = 1.0 / 5.0'),
    ('        return await self.get("/quote/v1/klines", params)','''        if start_time is not None and end_time is not None:
            from app.demo import cached_bars
            rows=cached_bars(symbol,interval,start_time,end_time)
            if rows is not None:return rows[:limit]
        return await self.get("/quote/v1/klines", params)'''))

for name in ('shared_demo.py','common_feed.py'):
    shutil.copyfile(src/name,out/name)
edit('web/index.html',('</header>', '''</header><div id="shared984" role="status">Checking shared scanner…</div>
<script>
async function shared984(){
 const node=document.getElementById("shared984");
 try{
  const res=await fetch("/demo/api/shared-input",{cache:"no-store",signal:AbortSignal.timeout(6000)});
  const d=await res.json();
  if(!res.ok||!d.healthy||Math.abs(Date.parse(res.headers.get("date"))-d.stamp)>15000)throw Error();
  node.style.cssText="padding:6px 16px;color:#99eed5";
  node.textContent="Shared Paper scanner · Latest 15m candle opened "+new Date(d.bar).toLocaleString();
 }catch{
  node.style.cssText="padding:6px 16px;background:#643622;color:#fff";
  node.textContent="Shared scanner unavailable or out of sync · Check entries";
 }
}
shared984();setInterval(shared984,10000);
</script>'''))

# Only the Demo overview excludes both pre-TP1 protection categories.
edit('web/index.html',
     ('Net PNL included in TPNL and results counted in Win Rate.',
      'Net PNL included in TPNL. Excluded from Win Rate.'),
     ('Pre-TP1 losses at the 0.5R','Pre-TP1 exits at the 0.5R'),
     ('excl. 0.5R exits', 'excl. 0.5R and 1.25R exits'))
