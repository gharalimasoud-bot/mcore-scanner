let busy983=false;
async function refresh983(){
 if(busy983||document.hidden||!$("live983").classList.contains("active"))return;
 busy983=true;
 try{
  const res=await fetch("/live983-status.json",{cache:"no-store",signal:AbortSignal.timeout(6000)});
  if(!res.ok)throw Error();
  const d=await res.json(),server=Date.parse(res.headers.get("date"));
  if(!Number.isFinite(server)||!Number.isFinite(d.stamp)||Math.abs(server-d.stamp)>30000||
     d.kill!==true||d.execution!==false||d.version!=="locked-hybrid")throw Error();
  $("lock983").textContent=d.parity?"Lock verified · Demo strategy files matched":"Trading blocked · strategy build mismatch";
  cards983("account983",{"Broker":"Disabled","Capital":"USDT futures equity","Private API":d.account_link?"Read only":"Disconnected",
    "Live quotes":d.venue_link?"Connected":"Unavailable","Markets":d.live_markets,"Subscriptions":d.live_symbols,
    "Book updates":d.live_books,"OB crossings":d.crossings,"Projected setups":d.qualified,
    "Skipped":d.declined,"Last filter":d.last_filter||"—","Leverage":"5×","Strategy files":d.modules});
  $("feed983").textContent="Demo reference · "+new Date(d.stamp).toLocaleString()+
    " · Tick sizes sampled "+new Date(d.reference_ms).toLocaleString();
  cards983("metrics983",{"Demo attempts":d.attempts,"Maker entries":d.maker,"Taker entries":d.taker,
    "Direct matches":d.routing.direct,"Maker matches":d.routing.passive,"Retry bounds only":d.routing.retry_bounds,
    "Insufficient evidence":d.routing.incomplete,"Mismatches":d.routing.mismatch,
    "Pending":d.pending,"Open positions":d.positions,"Resting TP intents":d.targets});
  $("recent983").textContent=d.recent.map(x=>new Date(x[0]).toLocaleString()+" · "+x[1]+" · "+x[2]).join("\n")||"Waiting for Demo attempts";
 }catch(e){
  $("lock983").textContent="Heartbeat unavailable · execution disabled";
  for(const id of ["account983","feed983","metrics983","recent983"])$(id).replaceChildren();
 }finally{busy983=false}
}
