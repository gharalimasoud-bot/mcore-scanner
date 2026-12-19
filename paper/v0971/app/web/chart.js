"use strict";

// Shared by the dashboard tab and existing direct chart URLs.
window.mountMcoreChart = function(root, record, visible = true, onSelect) {
const embedded = root !== document;
const isVisible = () => visible && !document.hidden;
const element = id => root.getElementById(id);
const query = new URLSearchParams(embedded
  ? {kind:record.kind, id:record.id, interval:record.kind === "trade" ? "15m" : "1h"}
  : location.search);
let kind = query.get("kind"), id = query.get("id");
const library = window.LightweightCharts;
const status = element("status");
const colors = {reward:"#25be91", risk:"#f16579", entry:"#a9c5e8", ob:"#b795ee"};
const known = value => typeof value === "number" && Number.isFinite(value);
const decimal = value => new Intl.NumberFormat("en-US", {
  useGrouping:false, maximumFractionDigits:20,
}).format(value);
const durations = {"15m":900,"1h":3600,"4h":14400,"1d":86400};
function priceFormat(tick, entry, fixed = false) {
  const size = Number(tick);
  const knownTick = Number.isFinite(size) && size > 0;
  let digits = Math.min(20, Math.max(2, 4 - Math.floor(Math.log10(Math.abs(entry) || 1))));
  if (knownTick) {
    const [mantissa, exponent = "0"] = size.toString().split("e");
    digits = Math.min(20, Math.max(0, (mantissa.split(".")[1]?.length ?? 0) - Number(exponent)));
  }
  const format = new Intl.NumberFormat("en-US", {useGrouping:false, minimumFractionDigits:fixed && knownTick ? digits : 0, maximumFractionDigits:digits});
  return {type:"custom", formatter:value => known(value) ? format.format(value) : "—",
    minMove:knownTick ? size : 10 ** -digits};
}
const date = ms => new Date(ms).toISOString().replace("T", " ").slice(0, 19);
const bar = candle => ({...candle, time: candle.timestamp / 1000});

if (!library) status.textContent = "The chart library could not load.";
else if (!["setup","trade"].includes(kind) || !id) status.textContent = "Chart record is missing.";
else return start();

function start() {
  const plot = element("plot"), canvas = element("shade");
  const selector = element("interval"), older = element("older");
  const compact = window.matchMedia("(max-width: 600px)");
  let interval = selector.value;
  const time = ms => Math.floor(ms / 1000 / durations[interval]) * durations[interval];
  const chart = library.createChart(plot, {
    autoSize:true,
    layout:{background:{color:"#10151d"}, textColor:"#b7c8de", attributionLogo:true, fontSize:compact.matches ? 10 : 12},
    grid:{vertLines:{color:"#202b3b"}, horzLines:{color:"#202b3b"}},
    rightPriceScale:{borderColor:"#344458",minimumWidth:76},
    timeScale:{timeVisible:true, secondsVisible:false, borderColor:"#344458"},
    handleScroll:{mouseWheel:false,pressedMouseMove:true,horzTouchDrag:true,vertTouchDrag:false},
    handleScale:{mouseWheel:false,pinch:true,axisPressedMouseMove:{time:true,price:true}},
  });
  const candles = chart.addSeries(library.CandlestickSeries, {
    upColor:colors.reward, downColor:colors.risk, borderVisible:false,
    wickUpColor:colors.reward, wickDownColor:colors.risk,
    autoscaleInfoProvider: base => {
      const visible = base();
      if (!visible || !state) return visible;
      const levels = [entry, initial, lastTarget, state.stop_loss, state.emergency_stop,
        state.ob_low, state.ob_high].filter(known);
      if (levels.length) {
        visible.priceRange.minValue = Math.min(visible.priceRange.minValue, ...levels);
        visible.priceRange.maxValue = Math.max(visible.priceRange.maxValue, ...levels);
      }
      return visible;
    },
  });
  compact.addEventListener("change", () => chart.applyOptions({layout:{fontSize:compact.matches ? 10 : 12}}));
  const markers = library.createSeriesMarkers(candles, []);
  const bars = new Map();
  let live, state, cursor, version, liveVersion, timer, request, finished, before;
  const high = element("candle-high"), low = element("candle-low");
  let rangePrice, hoveredTime, previousHigh, previousLow;
  function showRange(item) {
    if (!rangePrice || (previousHigh === item?.high && previousLow === item?.low)) return;
    previousHigh = item?.high;
    previousLow = item?.low;
    high.textContent = rangePrice(previousHigh);
    low.textContent = rangePrice(previousLow);
  }
  chart.subscribeCrosshairMove(event => {
    const item = event.seriesData.get(candles);
    hoveredTime = item?.time;
    showRange(item);
  });
  function refreshRange() {
    showRange(live && hoveredTime === live.time ? live : bars.get(hoveredTime));
  }
  let lines = [], zones = [], frame;
  let entry, firstTarget, lastTarget, initial, positionStart;
  let overlays=null, overlaySeries=[], overlayLines=[], overlayMarkers=[], overlayZones=[], overlayProfile=null;
  let overlayRequest=0, overlayKey=null, baseMarkers=[];
  const controls=element("indicator-controls"), snapshot=element("indicator-snapshot");
  const enabled=name=>!!controls.querySelector('input[value="'+name+'"]')?.checked;
  const rsiPanel=element("rsi-panel");
  let rsiSeries=[];
  // A native Lightweight Charts pane shares the candle time scale, scroll,
  // zoom and crosshair. No second chart or range synchronization is needed.
  function wheelPan(event){
    if(event.ctrlKey||event.metaKey){
      event.preventDefault();
      const scale=chart.timeScale(),old=scale.options().barSpacing;
      scale.applyOptions({barSpacing:Math.max(.5,Math.min(100,old*Math.exp(-event.deltaY*.002)))});
      return;
    }
    const delta=Math.abs(event.deltaX)>Math.abs(event.deltaY)?event.deltaX:event.deltaY;
    if(!delta)return;
    event.preventDefault();
    const scale=chart.timeScale(),unit=event.deltaMode===1?16:event.deltaMode===2?plot.clientWidth:1;
    scale.scrollToPosition(scale.scrollPosition()-delta*unit/Math.max(.5,scale.options().barSpacing),false);
  }
  plot.addEventListener("wheel",wheelPan,{passive:false});
  function showRsi(show){
    rsiPanel.hidden=!show;
    plot.closest("main").classList.toggle("rsi-open",show);
    if(!show&&chart.panes().length>1)chart.removePane(1);
  }
  function sizeRsiPane(){
    const pane=chart.panes()[1];
    if(!pane)return;
    pane.setHeight(Math.max(180,Math.round(plot.clientHeight*.31)));
  }
  function clearOverlays(){
    for(const s of overlaySeries)chart.removeSeries(s);
    for(const l of overlayLines)candles.removePriceLine(l);
    overlaySeries=[];overlayLines=[];overlayMarkers=[];overlayZones=[];overlayProfile=null;
    for(const s of rsiSeries)chart.removeSeries(s);rsiSeries=[];
  }
  const ON="#38bdf8", OFF="#f1f5f9";
  let signalEvidence=null, signalEvidencePending=false, titlePrice=null, titleFresh=false;
  const signalParts=()=>{const s=signalEvidence?.scores;return (state?.direction==="LONG"?s?.long_breakdown:s?.short_breakdown)||{}};
  const part=(k)=>{const p=signalParts();return (p.breakdown||p)[k]};
  const earned=k=>Number(part(k)?.earned_points)>0;
  const aligned=(key)=>{const p=part("multi_timeframe");return Number(p?.earned_points)>0&&p.components?.[key]?.status==="VALID"&&p.components[key].direction===(state?.direction==="LONG"?"BULLISH":"BEARISH")};
  const intervalEarned=(k,tf)=>{const p=part(k),a=p?.interval_breakdown?.[tf];return Number(p?.earned_points)>0&&a?.status!=="MISSING"&&Number(a?.[state?.direction==="LONG"?"long_strength":"short_strength"])>0};
  const tint=on=>on?ON:OFF;
  const groups={sma:()=>["1h","4h","1d"].some(tf=>aligned("sma_"+tf)),structure:()=>["1h","4h"].some(tf=>aligned("structure_"+tf)),liquidity:()=>earned("liquidity"),daily:()=>earned("daily_levels"),profile:()=>earned("volume_profile"),premium:()=>false,rsi:()=>earned("rsi_divergence"),elliott:()=>earned("elliott_wave")};
  function paintLights(){
    for(const input of controls.querySelectorAll("input[type=checkbox]")){
      const label=input.closest("label"), active=!!groups[input.value]?.();
      label.classList.toggle("score-lit",active);label.classList.toggle("score-unlit",!active);
      label.title=signalEvidence?.scores?(active?"Earned Direction points at signal":"No Direction points at signal"):"Signal evidence unavailable";
    }
    const list=element("indicator-lights");
    list.replaceChildren();
    for(const [name,on] of [["SMA 1H",aligned("sma_1h")],["SMA 4H",aligned("sma_4h")],["SMA 1D",aligned("sma_1d")],["Structure 1H",aligned("structure_1h")],["Structure 4H",aligned("structure_4h")],["RSI 1H",intervalEarned("rsi_divergence","1h")],["RSI 4H",intervalEarned("rsi_divergence","4h")],["Liquidity",earned("liquidity")],["FRVP",earned("volume_profile")],["Daily levels",earned("daily_levels")],["Elliott 1H",intervalEarned("elliott_wave","1h")],["Elliott 4H",intervalEarned("elliott_wave","4h")],["Premium / Discount",false]]){
      const el=document.createElement("span");el.className=on?"score-lit":"score-unlit";el.textContent=name;list.append(el);
    }
    element("indicator-light-note").textContent=signalEvidence?.scores?"Blue = points earned at signal · White = no points · "+state.direction:"Signal score evidence unavailable";
  }
  let recordVersion = 0;
  async function loadSignalEvidence(){
    if(signalEvidence||signalEvidencePending||!state)return;
    const versionAtStart = recordVersion;
    signalEvidencePending=true;
    try{
      const response=await fetch("/api/chart/"+kind+"/"+encodeURIComponent(id)+"/indicators?snapshot=signal",{cache:"no-store"});
      if(!response.ok)throw Error("Signal evidence unavailable");
      const data=await response.json();
      if(versionAtStart !== recordVersion)return;
      if(data.scores)signalEvidence=data;
      paintLights();renderOverlays();
    }catch{if(versionAtStart === recordVersion)paintLights()}finally{if(versionAtStart === recordVersion)signalEvidencePending=false;}
  }
  const countdown=element("candle-countdown"), countdownTimes=element("countdown-times");
  let clockOffset=null, clockSampleAt=0, countdownSecond=-1, countdownInterval="";
  const countdownRows=["1d","4h","1h","15m"].map(tf=>{
    const label=document.createElement("span"), value=document.createElement("span");
    label.textContent=tf.toUpperCase();value.className="clock";
    const pair=document.createElement("span");pair.className="timer-pair";
    pair.append(label,value);countdownTimes.append(pair);return {tf,label,value};
  });
  function observeServerClock(sent){
    if(!known(sent)||sent<=0)return;
    const local=Date.now(),offset=local-sent;
    // Prefer the lowest recent transit delay; periodically renew the baseline.
    if(clockOffset===null||local-clockSampleAt>60000||offset<clockOffset){
      clockOffset=offset;clockSampleAt=local;
    }
  }
  function updateCountdown(){
    if (!isVisible()) return;
    if(!state){countdown.hidden=true;return;}
    const now=Date.now()-(clockOffset??0);
    const second=Math.floor(now/1000);
    if(second!==countdownSecond||interval!==countdownInterval){
      countdownSecond=second;countdownInterval=interval;
      for(const {tf,label,value} of countdownRows){
        const span=durations[tf],remaining=span-((second%span+span)%span);
        const hours=Math.floor(remaining/3600),minutes=Math.floor(remaining%3600/60),seconds=remaining%60;
        const pad=n=>String(n).padStart(2,"0");
        value.textContent=hours||span>3600?hours+":"+pad(minutes)+":"+pad(seconds):minutes+":"+pad(seconds);
        label.classList.toggle("selected",tf===interval);value.classList.toggle("selected",tf===interval);
      }
    }
    countdown.hidden=false;
  }
  setInterval(updateCountdown,250);
  document.addEventListener("visibilitychange",()=>{if(isVisible())updateCountdown();});
  function updateTitle(){
    if(!state)return;
    const symbol=String(state.symbol||"").replace(/-SWAP-USDT$/i,"");
    if (!embedded) document.title=symbol+" · "+(known(titlePrice)?decimal(titlePrice):"—")+(titleFresh?"":" · STALE");
    updateCountdown();
  }
  function line(points,color,title,curved=false,style=0){
    if(points.length<2)return;
    const series=chart.addSeries(library.LineSeries,{color,lineWidth:curved?2:1,title,priceLineVisible:false,lastValueVisible:false,lineType:curved?2:0,lineStyle:style,crosshairMarkerVisible:false});
    series.setData(points);overlaySeries.push(series);
  }
  function level(value,title,color){
    if(!known(value))return;
    overlayLines.push(candles.createPriceLine({price:value,title,color,lineWidth:1,lineStyle:2,axisLabelVisible:true}));
  }
  function mark(t,label,color){
    const stamp=time(t*1000);
    if(bars.has(stamp)||live?.time===stamp)overlayMarkers.push({time:stamp,position:"aboveBar",shape:"circle",color,text:label});
  }
  function renderOverlays(){
    clearOverlays();
    paintLights();
    showRsi(enabled("rsi"));
    element("rsi-legend").replaceChildren();
    if(!overlays){markers.setMarkers(baseMarkers);redraw();return;}
    const o=overlays, mapTime=t=>time(t*1000);
    const sortedPoints=pts=>[...new Map(pts.map(p=>[mapTime(p.time),{time:mapTime(p.time),value:p.value}])).values()].sort((a,b)=>a.time-b.time);
    // Draw the actual closed-source SMA samples, not repeated stair-step
    // values on every lower-timeframe candle. Curves are visual only.
    if(enabled("sma"))for(const [tf,pts] of Object.entries(o.sma)){
      if(durations[tf]<durations[interval])continue;
      const available=new Set([...bars.keys(),...(live?[live.time]:[])]);
      const data=sortedPoints(pts).filter(p=>available.has(p.time));
      const color=aligned("sma_"+tf)?({"1h":"#38bdf8","4h":"#60a5fa","1d":"#818cf8"}[tf]):({"1h":"#f1f5f9","4h":"#bfc9d9","1d":"#94a3b8"}[tf]);
      line(data,color,"SMA50 "+tf.toUpperCase(),true,{"1h":0,"4h":2,"1d":3}[tf]);
    }
    if(enabled("daily")&&o.daily){for(const k of ["pdh","pdl","pdm"])level(o.daily[k],k.toUpperCase(),tint(earned("daily_levels")))}
    if(enabled("premium")&&o.premium){
      const p=o.premium,from=mapTime(p.from),to=mapTime(o.as_of/1000);
      overlayZones.push({from,to,upper:p.range_high,lower:p.equilibrium,color:"#f1f5f910"},{from,to,upper:p.equilibrium,lower:p.range_low,color:"#f1f5f910"});
      level(p.range_high,"Premium high",OFF);level(p.equilibrium,"EQ 50%",OFF);level(p.range_low,"Discount low",OFF);
    }
    if(enabled("profile")&&o.profile){const p=o.profile;level(p.poc.price,"POC 1H",tint(earned("volume_profile")));level(p.vah,"VAH",tint(earned("volume_profile")));level(p.val,"VAL",tint(earned("volume_profile")));overlayProfile=p;}
    if(enabled("liquidity")&&o.liquidity){
      for(const l of [...o.liquidity.levels].sort((a,b)=>Math.abs(a.price-entry)-Math.abs(b.price-entry)).slice(0,12))level(l.price,(l.touches>1?(l.side==="BUY_SIDE"?"EQH":"EQL"):(l.side==="BUY_SIDE"?"BSL":"SSL"))+" 1H",tint(earned("liquidity")));
      for(const s of o.liquidity.sweeps)mark(s.time,s.type==="BUY_SIDE_SWEEP"?"BSL sweep":"SSL sweep",tint(earned("liquidity")&&s.direction===(state.direction==="LONG"?"BULLISH":"BEARISH")));
    }
    if(enabled("structure"))for(const [tf,s] of Object.entries(o.structure)){
      if(durations[tf]<durations[interval])continue;
      for(const e of s.events){const c=tint(aligned("structure_"+tf)&&e.direction===(state.direction==="LONG"?"BULLISH":"BEARISH"));line(sortedPoints([{time:e.from,value:e.price},{time:e.to,value:e.price}]),c,e.type);mark(e.to,e.type+" "+tf,c)}
    }
    if(enabled("elliott"))for(const [tf,e] of Object.entries(o.elliott)){
      if(durations[tf]<durations[interval])continue;
      line(sortedPoints(e.points),tint(intervalEarned("elliott_wave",tf)),"Elliott "+tf);
      for(const p of e.points)mark(p.time,"W"+p.label+" "+tf,tint(intervalEarned("elliott_wave",tf)));
    }
    if(enabled("rsi")){
      const legend=element("rsi-legend");
      const seriesTimes=[...bars.keys(),...(live?[live.time]:[])].sort((a,b)=>a-b);
      // White-space points preserve a common timeline without inventing RSI values.
      for(const [tf,r] of Object.entries(o.rsi)){
        const scored=intervalEarned("rsi_divergence",tf), color=tint(scored);
        const points=sortedPoints(r.points);
        if(!points.length)continue;
        const s=chart.addSeries(library.LineSeries,{color,lineWidth:2,lineStyle:tf==="4h"?2:0,
          title:"RSI14 "+tf.toUpperCase(),priceLineVisible:false,lastValueVisible:true,
          priceFormat:{type:"price",precision:2,minMove:.01},
          autoscaleInfoProvider:()=>({priceRange:{minValue:0,maxValue:100}})},1);
        const byTime=new Map(points.map(p=>[p.time,p]));
        for(const t of seriesTimes)if(!byTime.has(t))byTime.set(t,{time:t});
        s.setData([...byTime.values()].sort((a,b)=>a.time-b.time));rsiSeries.push(s);
        const label=document.createElement("span");
        label.style.color=color;
        label.textContent=(tf==="4h"?"┄ ":"━ ")+"RSI "+tf.toUpperCase()+" · "+points.at(-1).value.toFixed(2);
        legend.append(label);
        for(const d of r.divergences){
          const c=tint(scored&&d.side===(state.direction==="LONG"?"bullish":"bearish"));
          line(sortedPoints(d.points),c,"RSI "+d.kind+" "+tf);
          mark(d.confirmed,"RSI "+d.side+" "+tf,c);
          const divPoints=sortedPoints(d.points.filter(p=>known(p.rsi)).map(p=>({time:p.time,value:p.rsi})));
          if(divPoints.length>=2){
            const div=chart.addSeries(library.LineSeries,{color:c,lineWidth:2,lineStyle:2,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false},1);
            div.setData(divPoints);rsiSeries.push(div);
          }
        }
      }
      if(rsiSeries.length){
        for(const v of [30,45,50,55,70])rsiSeries[0].createPriceLine({price:v,color:v===50?"#a7b6cc":v===30||v===70?"#829fc5":"#536273",lineWidth:1,lineStyle:v===50?0:2,axisLabelVisible:true,title:v===70?"Overbought":v===30?"Oversold":String(v)});
        element("rsi-note").textContent="0–100 · 1H solid / 4H dashed · closed candles";
        chart.priceScale("right",1).applyOptions({autoScale:true,scaleMargins:{top:.05,bottom:.05}});
        requestAnimationFrame(sizeRsiPane);
      }else element("rsi-note").textContent="RSI evidence unavailable";
    }
    markers.setMarkers([...baseMarkers,...overlayMarkers].sort((a,b)=>a.time-b.time));
    redraw();
  }
  async function loadOverlays(){
    if(!state)return;
    const key=snapshot.value+"|"+(snapshot.value==="signal"?state.created_at_ms:Math.floor(Date.now()/3600000));
    if(key===overlayKey)return;
    const request=++overlayRequest;
    element("indicator-summary").textContent="Loading scoring evidence…";
    try{
      const response=await fetch("/api/chart/"+kind+"/"+encodeURIComponent(id)+"/indicators?snapshot="+snapshot.value,{cache:"no-store"});
      if(!response.ok)throw Error("Indicator request "+response.status);
      const data=await response.json();if(request!==overlayRequest)return;
      overlays=data;overlayKey=data.missing.length?null:key;
      if(snapshot.value==="signal"&&data.scores)signalEvidence=data;else loadSignalEvidence();
      const s=data.scores;
      const summary=(s?"LONG "+s.long+" / SHORT "+s.short+" · Coverage "+s.coverage+"%":"Score unavailable")+" · "+date(data.as_of)+" UTC · Closed candles only"+(data.missing.length?" · Missing: "+data.missing.join(", "):"");
      element("indicator-summary").textContent=summary;
      renderOverlays();
    }catch(error){if(request===overlayRequest)element("indicator-summary").textContent=error.message}
  }
  controls.addEventListener("change",e=>{if(e.target===snapshot){overlayKey=null;overlays=null;renderOverlays();loadOverlays()}else renderOverlays()});

  let stream, streamSymbol, feedFresh=false, lastTick=null, liveFrame=0;
  function showFeed(){
    if(!state?.active) return;
    status.textContent = !live ? 'Waiting for current Toobit candle…' : feedFresh ? 'LIVE · Toobit last price' : 'STALE · last candle retained';
  }
  function closeFeed(){
    stream?.close(); stream=null; streamSymbol=null; feedFresh=false; lastTick=null; titleFresh=false;updateTitle();
    cancelAnimationFrame(liveFrame); liveFrame=0;
  }
  function drawTick(){
    liveFrame=0;
    if(!state?.active || !live || !lastTick || !feedFresh) return;
    if(time(lastTick.stamp)!==live.time) return; // wait for authoritative open at rollover
    live={...live,high:Math.max(live.high,lastTick.high),low:Math.min(live.low,lastTick.low),close:lastTick.price};
    candles.update(live); refreshRange(); redraw(); showFeed();
  }
  function connectFeed(){
    if(!state || !isVisible()){closeFeed();return;}
    if(stream && streamSymbol===state.symbol)return;
    closeFeed(); streamSymbol=state.symbol;
    const source=new EventSource('/api/market/prices/stream?symbols='+encodeURIComponent(streamSymbol));
    stream=source;
    source.onmessage=e=>{
      if(stream!==source)return;
      try{
        const frame=JSON.parse(e.data), quote=frame.quotes?.[streamSymbol];
        observeServerClock(frame.sent_ms);
        if(!frame.connected || quote===null){feedFresh=false;titleFresh=false;updateTitle();showFeed();return;}
        if(!Array.isArray(quote))return;
        const [price,venue,received]=quote, stamp=venue??received;
        if(!known(price)||price<=0||!known(stamp)||!known(frame.sent_ms)||stamp>frame.sent_ms||frame.sent_ms-stamp>10000)return;
        if(lastTick && stamp<lastTick.stamp)return;
        const same=lastTick && time(lastTick.stamp)===time(stamp);
        lastTick={price,stamp,received,high:same?Math.max(lastTick.high,price):price,low:same?Math.min(lastTick.low,price):price};
        feedFresh=true;titlePrice=price;titleFresh=true;updateTitle();
        if(!liveFrame)liveFrame=requestAnimationFrame(drawTick);
        showFeed();
      }catch{feedFresh=false;titleFresh=false;updateTitle();showFeed();}
    };
    source.onerror=()=>{if(stream===source){feedFresh=false;titleFresh=false;updateTitle();showFeed();}};
  }

  function redraw() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      const ratio = devicePixelRatio;
      updateCountdown();
      const width = chart.timeScale().width(), height = chart.paneSize(0).height;
      canvas.width = width * ratio;
      canvas.height = height * ratio;
      canvas.style.width = width + "px";
      canvas.style.height = height + "px";
      const ctx = canvas.getContext("2d");
      ctx.scale(ratio, ratio);
      for (const zone of [...zones,...overlayZones]) {
        const {from, to, upper, lower, color} = zone;
        const x1 = chart.timeScale().timeToCoordinate(from);
        const x2 = chart.timeScale().timeToCoordinate(to);
        const y1 = candles.priceToCoordinate(upper), y2 = candles.priceToCoordinate(lower);
        if ([x1,x2,y1,y2].every(known)) {
          ctx.fillStyle = color;
          ctx.fillRect(x1, Math.min(y1,y2), Math.max(2,x2-x1), Math.abs(y2-y1));
        }
      }
      if(overlayProfile){const max=Math.max(...overlayProfile.bins.map(b=>b.volume));if(max>0)for(const b of overlayProfile.bins){const y1=candles.priceToCoordinate(b.high),y2=candles.priceToCoordinate(b.low);if(!known(y1)||!known(y2))continue;const w=width*.18*b.volume/max;ctx.fillStyle=b.index>=overlayProfile.value_area_indices[0]&&b.index<=overlayProfile.value_area_indices[1]?(earned("volume_profile")?"#38bdf850":"#f1f5f930"):"#f1f5f918";ctx.fillRect(width-w,Math.min(y1,y2),w,Math.max(1,Math.abs(y2-y1)))}}
    });
  }

  chart.timeScale().subscribeVisibleLogicalRangeChange(redraw);
  new ResizeObserver(redraw).observe(plot);
  plot.addEventListener("pointermove", redraw);
  plot.addEventListener("wheel", redraw);

  function row(parent, text, tag = "li") {
    const item = document.createElement(tag);
    item.textContent = text;
    element(parent).append(item);
  }

  function render() {
    const targets = state.targets.slice(0, 8);
    entry = state.entry_price ?? state.entry;
    initial = state.initial_stop;
    firstTarget = targets[0];
    lastTarget = targets.at(-1);
    positionStart = state.opened_at_ms ?? state.created_at_ms;
    const format = priceFormat(state.tick, entry);
    rangePrice = Number(state.tick) > 0 ? priceFormat(state.tick, entry, true).formatter
      : value => known(value) ? decimal(value) : "—";
    previousHigh = previousLow = null;
    refreshRange();
    const price = format.formatter;
    candles.applyOptions({priceFormat:format});
    element("title").textContent = state.symbol + " · " + state.direction;
    if(titlePrice===null)titlePrice=live?.close??[...bars.values()].at(-1)?.close??null;
    updateTitle();
    element("context").textContent = "Toobit · " + interval + " · " + (state.status==="WAITING_1M_RETEST"?(state.retest_confirmed_at_ms?"15m confirmed · Awaiting live entry":"Awaiting 15m close inside OB"):state.status) +
      (state.active ? "" : " · Frozen");
    for (const name of ["metrics","levels","fills"]) element(name).replaceChildren();
    for (const line of lines) candles.removePriceLine(line);
    lines = [];
    function level(name, value, color, distance = false) {
      if (!known(value)) return;
      const gap = distance && entry > 0 ? Number(Math.abs(value - entry).toPrecision(12)) : null;
      const detail = gap === null ? "" : " · Δ " + price(gap) + " (" + decimal(Number((gap / entry * 100).toPrecision(8))) + "%)";
      row("levels", name + " · " + price(value) + detail);
      lines.push(candles.createPriceLine({price:value, color, title:name,
        lineWidth:1, lineStyle:name === "Entry" ? 0 : 2, axisLabelVisible:true}));
    }
    level("Entry", entry, colors.entry);
    level("Initial / Structural SL", initial, colors.risk, true);
    level(state.target_index > 0 ? "Trailing SL" : "Execution SL", state.stop_loss, "#ffab77", true);
    level("Emergency SL", state.emergency_stop, "#ff7755", true);
    level("OB high", state.ob_high, colors.ob);
    level("OB low", state.ob_low, colors.ob);
    targets.forEach((value,i) => {
      const label = "TP" + (i + 1);
      const achieved = known(state.target_index) ? (state.target_index > i ? " ✓" : " ○") : "";
      level(label + achieved, value, colors.reward, true);
    });
    function metric(label,value,suffix="") {
      if (known(value)) row("metrics",label + " · " + (suffix === " USD" ? value.toFixed(2) : decimal(suffix ? Number(value.toPrecision(6)) : value)) + suffix,"span");
    }
    metric("Initial qty", state.initial_quantity);
    metric("Remaining qty", state.remaining_quantity);
    metric("Structural R", state.structural_r, " USD");
    metric("Execution R", state.execution_r, " USD");
    const risk = Math.abs(entry - initial);
    if (known(initial) && risk > 0) {
      metric("Gross projected RR · TP1 / initial SL", Math.abs(firstTarget-entry)/risk, "R");
      if (targets.length > 1) metric("Gross projected RR · TP"+targets.length+" / initial SL",
        Math.abs(lastTarget-entry)/risk, "R");
    }
    if (state.accounting) metric("Recorded realized RR · "+state.accounting.fee_status.toLowerCase()+" fees",
      state.accounting.realized_rr, "R");

    const tape = [];
    function event(label, ms, markerMs, value, qty, color) {
      if (!known(ms)) return;
      tape.push({label, ms, markerMs, value, qty, color});
    }
    event("1H BOS close",state.five_min_confirmed_at_ms,state.five_min_confirmed_at_ms-1,
      null,null,colors.ob);
    event("15m close inside OB",state.retest_confirmed_at_ms,state.retest_confirmed_at_ms-1,null,null,colors.ob);
    for (const fill of state.executions || []) {
      event(fill.side === "ENTRY" ? "Entry fill" : fill.execution_key, fill.timestamp_ms,
        fill.timestamp_ms, fill.price, fill.quantity, fill.side === "ENTRY" ? colors.entry : colors.reward);
    }
    if (!(state.executions || []).some(fill => fill.side === "ENTRY")) {
      event("Recorded entry",state.opened_at_ms,state.opened_at_ms,entry,state.initial_quantity,colors.entry);
    }
    let closed = 0;
    for (const item of state.events || []) {
      const details = JSON.parse(item.details_json || "{}");
      const cumulative = details.closed_quantity;
      const delta = known(cumulative) && cumulative >= closed ? cumulative - closed : null;
      if (known(delta)) closed = cumulative;
      if ((state.executions || []).some(fill => fill.side === "EXIT" &&
          fill.timestamp_ms === item.timestamp_ms && fill.price === item.price)) continue;
      event(item.event_type,item.timestamp_ms,item.timestamp_ms,item.price,delta,colors.risk);
    }
    tape.sort((a,b) => a.ms-b.ms);
    const plotted = [];
    for (const item of tape) {
      row("fills",date(item.ms) + " · " + item.label +
        (known(item.value) ? " @ " + price(item.value) : "") +
        (known(item.qty) ? " · qty " + decimal(item.qty) : ""));
      const t = time(item.markerMs);
      if (bars.has(t) || live?.time === t) {
        plotted.push({time:t, position:"aboveBar", shape:"circle", text:item.label, color:item.color});
      }
    }
    if (!tape.length) row("fills","No recorded fills or confirmations.");
    baseMarkers=plotted;markers.setMarkers([...baseMarkers,...overlayMarkers].sort((a,b)=>a.time-b.time));
    if (state.trade_id) {
      const item = document.createElement("a");
      item.href = "/chart?" + new URLSearchParams({kind:"trade", id:state.trade_id, interval});
      item.textContent = "Open linked trade chart";
      if (embedded) item.onclick = event => {
        event.preventDefault();
        selectRecord("trade", String(state.trade_id), state.symbol);
      };
      element("metrics").append(item);
    }
  }

  function updateZones() {
    zones = [];
    const times = [...bars.keys(), ...(live ? [live.time] : [])];
    if (!times.length) return;
    const end = times.at(-1);
    function zone(start, lower, upper, color, stop) {
      if (![start,lower,upper].every(known)) return;
      const from = times.find(t => t >= time(start));
      const to = stop ? times.findLast(t => t <= time(stop)) : end;
      if (from !== undefined && to >= from) zones.push({from,to,lower,upper,color});
    }
    zone(state.created_at_ms,state.ob_low,state.ob_high,"#b795ee25",state.closed_at_ms);
    const sign = state.direction === "LONG" ? 1 : -1;
    if (sign*(lastTarget-entry)>0) zone(positionStart,entry,lastTarget,"#25be913c",state.closed_at_ms);
    if (known(initial) && sign*(entry-initial)>0) zone(positionStart,initial,entry,"#f165793d",state.closed_at_ms);
    redraw();
  }

  function apply(data, initialLoad, requestedAt) {
    const previousLive = live;
    if(data.state) state=data.state;
    if(data.live){
      const official=bar(data.live);
      if(previousLive?.time===official.time){
        official.high=Math.max(official.high,previousLive.high);
        official.low=Math.min(official.low,previousLive.low);
        if(lastTick && time(lastTick.stamp)===official.time && lastTick.received>=requestedAt)official.close=lastTick.price;
      }
      if(lastTick && time(lastTick.stamp)===official.time){
        official.high=Math.max(official.high,lastTick.high); official.low=Math.min(official.low,lastTick.low);
        if(lastTick.received>=requestedAt)official.close=lastTick.price;
      }
      live=official;
    }else if(!state?.active){live=null;}
    // Preserve the last observed candle through REST/stream interruptions.
    const incoming = data.candles.map(bar);
    for (const item of incoming) bars.set(item.time,item);
    if (live && incoming.at(-1)?.time >= live.time) live = null;
    if(!state?.active)live=null;
    const reset = initialLoad || (previousLive && live && live.time!==previousLive.time && !bars.has(previousLive.time)) || (previousLive &&
      (incoming.some(item => item.time < previousLive.time) ||
      (!live && !bars.has(previousLive.time))));
    if (reset) candles.setData([...bars.values(), ...(live ? [live] : [])]);
    else {
      for (const item of incoming) candles.update(item);
      if (live && data.live) candles.update(live);
    }
    cursor = data.cursor;
    liveVersion = data.live_version;
    version = data.version;
    if (data.state || reset || incoming.length || data.live) render();
    connectFeed();
    loadOverlays();
    if (initialLoad || incoming.length)renderOverlays();
    if (initialLoad) {
      before = data.before;
      older.hidden = before == null;
      chart.timeScale().fitContent();
    }
    updateZones();
  }

  function suspend() {
    clearTimeout(timer);
    request?.abort();
    closeFeed();
  }

  async function fetchChart(params, controller) {
    params.set("interval", interval);
    const response = await fetch("/api/chart/" + kind + "/" + encodeURIComponent(id) + "?" + params,
      {signal:controller.signal, cache:"no-store"});
    if (!response.ok) throw Error("Chart request failed (" + response.status + ").");
    return response.json();
  }

  older.addEventListener("click", async () => {
    if (request || before == null) return;
    clearTimeout(timer);
    const controller = new AbortController();
    request = controller;
    older.disabled = true;
    try {
      const data = await fetchChart(new URLSearchParams({before}), controller);
      if (controller.signal.aborted) return;
      const scale = chart.timeScale();
      const range = scale.getVisibleLogicalRange();
      const previous = [...bars];
      bars.clear();
      for (const item of data.candles.map(bar)) bars.set(item.time,item);
      for (const [t,item] of previous) bars.set(t,item);
      candles.setData([...bars.values(), ...(live ? [live] : [])]);
      if (range) scale.setVisibleLogicalRange({
        from:range.from + data.candles.length, to:range.to + data.candles.length,
      });
      before = data.before;
      older.hidden = before == null;
      status.textContent = "";
      render();
      updateZones();
    } catch (error) {
      if (!controller.signal.aborted) status.textContent = error.message;
    } finally {
      if (request === controller) {
        request = null;
        older.disabled = false;
        if (isVisible() && !finished) timer = setTimeout(poll, 5000);
      }
    }
  });

  function selectInterval() {
    suspend();
    request = null;
    interval = selector.value;
    overlayRequest++;overlayKey=null;overlays=null;baseMarkers=[];clearOverlays();
    hoveredTime = undefined;
    showRange();
    bars.clear();
    state = live = cursor = version = liveVersion = before = null;
    finished = false;
    zones = [];
    markers.setMarkers([]);
    for (const line of lines) candles.removePriceLine(line);
    lines = [];
    candles.setData([]);
    for (const name of ["metrics","levels","fills"]) element(name).replaceChildren();
    older.hidden = true;
    older.disabled = false;
    status.textContent = "Loading Toobit data…";
    redraw();
    poll();
  }

  async function poll() {
    clearTimeout(timer);
    if (!isVisible() || finished || request) return;
    const controller = new AbortController();
    request = controller;
    const params = new URLSearchParams();
    if (cursor != null) params.set("after",cursor);
    else if (state) params.set("after",0);
    if (version) params.set("version",version);
    if (liveVersion) params.set("live_version",liveVersion);
    try {
      const requestedAt=Date.now();
      const data = await fetchChart(params, controller);
      if (controller.signal.aborted) return;
      apply(data,!state,requestedAt);
      finished = !state.active && !data.more_after;
      if(state.active)showFeed();else status.textContent=bars.size?"":"No recorded candles in this window.";
    } catch (error) {
      if (!controller.signal.aborted) status.textContent = error.message;
    } finally {
      if (request === controller) {
        request = null;
        if (isVisible() && !finished) timer = setTimeout(poll, 5000);
      }
    }
  }

  function selectRecord(nextKind, nextId, symbol) {
    if (kind === nextKind && id === nextId) return;
    kind = nextKind;
    id = nextId;
    recordVersion++;
    signalEvidence = null;
    signalEvidencePending = false;
    titlePrice = null;
    if (embedded) onSelect({kind,id,symbol});
    else {
      const url = new URL(location.href);
      url.searchParams.set("kind", kind);
      url.searchParams.set("id", id);
      url.searchParams.set("interval", selector.value);
      history.replaceState(null, "", url);
      document.title = symbol;
    }
    selectInterval();
    element("title").textContent = symbol;
    for (const name of ["context","indicator-summary","indicator-lights","indicator-light-note","rsi-legend"])
      element(name).replaceChildren();
    updateCountdown();
  }
  const picker = setupPicker(selectRecord);
  selector.addEventListener("change", selectInterval);
  if (Object.hasOwn(durations,query.get("interval"))) {
    selector.value = interval = query.get("interval");
  }
  document.addEventListener("visibilitychange", () => {
    if (!isVisible()) suspend();
    else poll();
  });
  window.addEventListener("pagehide",suspend);
  window.addEventListener("pageshow",poll);
  poll();
  return {
    hide() {
      if (!visible) return;
      visible = false;
      element("symbols").open = false;
      suspend();
      picker.pause();
    },
    show(next) {
      const resume = !visible;
      visible = true;
      if (resume) picker.refresh();
      if (next.kind !== kind || next.id !== id) selectRecord(next.kind, next.id, next.symbol);
      else if (resume) {
        if (state) connectFeed();
        poll();
      }
    }
  };
}

function setupPicker(selectRecord) {
  const menu = element("symbols"), toggle = menu.querySelector("summary");
  const groups = [element("positions"), element("signals")];
  const books = new Map(), nodes = new Map();
  let rows = [[], []], fee, source, subscription, generation, offset = Infinity;
  let polling, timer, staleList = false;

  function subscribe(symbols) {
    const key = symbols.join(",");
    if (key === subscription) return;
    source?.close();
    subscription = key;
    books.clear();
    if (!key) return;
    const stream = new EventSource("/api/market/prices/stream?" +
      new URLSearchParams({symbols:key, view:"book"}));
    source = stream;
    stream.onmessage = event => {
      if (source !== stream) return;
      try {
        const frame = JSON.parse(event.data), sent = frame.sent_ms;
        if (!frame.connected || !known(sent)) return books.clear();
        if (generation !== frame.generation) books.clear();
        generation = frame.generation;
        offset = Math.min(offset, Date.now() - sent);
        for (const [symbol, quote] of Object.entries(frame.quotes)) {
          const [_, venue, received, bid, ask, type] = quote || [];
          if (type !== "mid" || !known(bid) || !known(ask) || bid <= 0 || ask < bid ||
              !known(received) || received > sent || (venue != null && !known(venue))) {
            books.delete(symbol);
            continue;
          }
          const stamp = Math.min(received, venue ?? received);
          if (stamp >= (books.get(symbol)?.stamp ?? 0)) books.set(symbol, {bid, ask, stamp});
        }
      } catch { books.clear(); }
    };
    stream.onerror = () => {
      if (source !== stream) return;
      books.clear();
      if (stream.readyState === EventSource.CLOSED) subscription = null;
    };
  }

  async function refresh() {
    if (!isVisible() || polling) return;
    const controller = new AbortController();
    polling = controller;
    const timeout = setTimeout(() => controller.abort(), 8000);
    try {
      const [active, pending] = await Promise.all(["trades/active?display=true","setups"].map(async path => {
        const response = await fetch("/api/v093/" + path, {cache:"no-store", signal:controller.signal});
        if (!response.ok) throw Error();
        return response.json();
      }));
      if (polling !== controller) return;
      if (!Array.isArray(active.trades) || !Array.isArray(pending.setups)) throw Error();
      rows = [active.trades, pending.setups.filter(x => x.status === "WAITING_1M_RETEST")];
      fee = active.exit_fee_rate;
      subscribe([...new Set(rows.flat().map(x => x.symbol))].sort());
      staleList = false;
    } catch {
      if (polling === controller) staleList = true;
    } finally {
      clearTimeout(timeout);
      if (polling === controller) {
        polling = null;
        element("list-warning").hidden = !staleList;
        element("list-warning").textContent = "List stale · Retrying…";
        paint();
        timer = setTimeout(refresh, 5000);
      }
    }
  }

  function paint() {
    if (!menu.open) return;
    const now = Date.now() - offset, keep = new Set();
    rows.forEach((items, group) => {
      const box = groups[group], trade = group === 0;
      const records = items.map(row => {
        const key = (trade ? "trade:" : "setup:") + (trade ? row.trade_id : row.ob_id);
        const long = row.direction === "LONG", book = books.get(row.symbol);
        const fresh = book && now - book.stamp < 5000 && !staleList;
        // Mark positions on exit, and measure setups on entry.
        const useBid = trade ? long : !long;
        const price = book && (useBid ? book.bid : book.ask);
        const value = !fresh ? NaN : trade
          ? ((price - row.entry_price) * (long ? 1 : -1) - price * fee) * row.remaining_quantity
          : row.entry > 0 ? Math.abs(price - row.entry) / row.entry * 100 : NaN;
        return {key, row, value, rank:known(value) ? value : Infinity};
      });
      if (!trade) records.sort((a,b) => a.rank - b.rank || a.key.localeCompare(b.key));
      const count = box.previousElementSibling.querySelector("small");
      if (count.textContent !== String(items.length)) count.textContent = items.length;
      box.nextElementSibling.hidden = !!items.length || staleList;
      records.forEach(({key,row,value}, i) => {
        keep.add(key);
        let button = nodes.get(key);
        if (!button) {
          button = document.createElement("button");
          button.type = "button";
          button.append(document.createElement("b"),document.createElement("span"),document.createElement("span"));
          button.onclick = () => {
            menu.open = false;
            toggle.focus({preventScroll:true});
            selectRecord(trade ? "trade" : "setup", String(trade ? row.trade_id : row.ob_id), row.symbol);
          };
          nodes.set(key, button);
        }
        const [name, side, metric] = button.children;
        const label = row.symbol.replace(/-SWAP-USDT$/i,"");
        const text = !known(value) ? "STALE" : trade
          ? (value >= 0 ? "+$" : "−$") + Math.abs(value).toFixed(2)
          : value > 0 && value < .005 ? "<0.01%" : value.toFixed(2) + "%";
        if (name.textContent !== label) name.textContent = label;
        if (side.textContent !== row.direction) side.textContent = row.direction;
        if (side.className !== row.direction) side.className = row.direction;
        if (metric.textContent !== text) metric.textContent = text;
        const tone = !known(value) ? "stale" : !trade ? "" : value >= 0 ? "LONG" : "SHORT";
        if (metric.className !== tone) metric.className = tone;
        button.classList.toggle("current", key === kind + ":" + id);
        if (box.children[i] !== button) box.insertBefore(button, box.children[i] || null);
      });
    });
    for (const [key, node] of nodes) if (!keep.has(key)) { node.remove(); nodes.delete(key); }
  }
  menu.addEventListener("toggle", paint);
  document.addEventListener("pointerdown", e => { if (!e.composedPath().includes(menu)) menu.open = false; });
  menu.addEventListener("keydown", e => {
    if (e.key === "Escape") { menu.open = false; toggle.focus(); }
  });
  function pause() {
    clearTimeout(timer);
    polling?.abort(); polling = null;
    source?.close(); source = null; subscription = null; books.clear();
  }
  document.addEventListener("visibilitychange", () => !isVisible() ? pause() : refresh());
  window.addEventListener("pagehide", pause);
  window.addEventListener("pageshow", e => { if (e.persisted) refresh(); });
  setInterval(() => { if (isVisible() && menu.open) paint(); }, 350);
  refresh();
  return {pause, refresh};
}
};
if (document.getElementById("plot")) window.mountMcoreChart(document);
