from pathlib import Path
p=Path('../paper/v0971/app/web/index.html')
s=p.read_text()
assert 'id="live983"' not in s
s=s.replace('</nav>','<button data-page="live983">LIVE</button></nav>',1)
s=s.replace('<main>','''<main>
<section id="live983" class="page">
<div class="heading"><h1>LIVE · v0.983</h1><strong style="color:#ffd880">LIVE LOCKED</strong></div>
<div class="card"><h2>Exchange account</h2>
<p id="lock983">Checking shadow heartbeat…</p>
<p>Isolated · 5× · 5% margin · One position maximum · Starting allocation 30 USDT</p>
<p class="muted">Private feed disconnected. No order transport. Account values are unavailable.</p>
<div id="account983" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px"></div></div>
<div class="card"><h2>Maker shadow · public data</h2>
<p class="muted">Forward observations only. A quote crossing the spread fails POST_ONLY. Taker comparisons use displayed depth. Fees excluded until verified.</p>
<p id="feed983"></p><div id="metrics983" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px"></div>
<h3>Recent signals and rejection reasons</h3><div id="recent983"></div></div>
</section>''',1)
s=s.replace('function showPage(page){','''function cards983(id,values){
 const nodes=Object.entries(values).map(([label,value])=>{
  const el=document.createElement("div"),k=document.createElement("div"),v=document.createElement("strong");
  el.className="overview-metric";k.className="label";k.textContent=label;v.textContent=value??"—";
  el.append(k,v);return el;
 });
 $(id).replaceChildren(...nodes);
}
cards983("account983",Object.fromEntries(["Authentication","Strategy equity","Balance","Available margin","Positions","Intended entry","Executed entry","Unrealized PNL","Realized PNL","Leveraged PNL %","Daily PNL","Drawdown","Win rate","Funding","Slippage","Protective stop","Order history","Actual fills","Maker % by notional","Taker % by notional","Maker fees","Taker fees","Estimated savings"].map(k=>[k,null])));
let busy983=false;
async function refresh983(){
 if(busy983||document.hidden||!$("live983").classList.contains("active"))return;
 busy983=true;
 try{
  const res=await fetch("/live983-status.json",{cache:"no-store",signal:AbortSignal.timeout(6000)});
  if(!res.ok)throw Error();
  const d=await res.json();
  if(Math.abs(Date.parse(res.headers.get("date"))-d.stamp)>30000||!d.kill)throw Error();
  $("lock983").textContent="Emergency lock engaged · Activation disabled";
  $("feed983").textContent="Shadow feed "+d.feed+" · "+new Date(d.stamp).toISOString();
  cards983("metrics983",{"Entry size eligible":d.eligible[0],"3 × 50% feasible":d.eligible[1],"3 × 75% feasible":d.eligible[2],
   "Signals":d.signals,"Crossing quotes":d.cross,"Resting":d.resting,"Cancelled":d.cancelled,"Cancelled unfilled":d.unfilled,
   "Maker fills":d.fills,"Average first fill (ms)":d.fill_ms,"Taker quotes":d.baseline,"Paired fills":d.paired,
   "Gross price savings (USDT)":d.gross_delta});
  $("recent983").textContent=d.recent.map(x=>x.join(" · ")).join("  |  ")||"No new signals observed";
 }catch(e){
  $("lock983").textContent="ERROR · heartbeat or lock unverified · trading disabled";
  for(const id of ["feed983","metrics983","recent983"])$(id).replaceChildren();
 }finally{busy983=false}
}
setInterval(refresh983,10000);
function showPage(page){''',1).replace('  if(page==="watchlist")renderWatch();','  if(page==="live983")refresh983();\n  if(page==="watchlist")renderWatch();',1)
p.write_text(s)
