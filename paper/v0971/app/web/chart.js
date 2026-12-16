"use strict";

const element = id => document.getElementById(id);
const query = new URLSearchParams(location.search);
const kind = query.get("kind"), id = query.get("id");
const library = window.LightweightCharts;
const status = element("status");
const colors = {reward:"#25be91", risk:"#f16579", entry:"#a9c5e8", ob:"#b795ee"};
const known = value => typeof value === "number" && Number.isFinite(value);
const decimal = value => new Intl.NumberFormat("en-US", {
  useGrouping:false, maximumFractionDigits:20,
}).format(value);
const durations = {"15m":900,"1h":3600,"4h":14400,"1d":86400};
function priceFormat(tick, entry) {
  const size = Number(tick);
  const knownTick = Number.isFinite(size) && size > 0;
  let digits = Math.min(20, Math.max(2, 4 - Math.floor(Math.log10(Math.abs(entry) || 1))));
  if (knownTick) {
    const [mantissa, exponent = "0"] = size.toString().split("e");
    digits = Math.min(20, Math.max(0, (mantissa.split(".")[1]?.length ?? 0) - Number(exponent)));
  }
  const format = new Intl.NumberFormat("en-US", {useGrouping:false, maximumFractionDigits:digits});
  return {type:"custom", formatter:value => known(value) ? format.format(value) : "—",
    minMove:knownTick ? size : 10 ** -digits};
}
const date = ms => new Date(ms).toISOString().replace("T", " ").slice(0, 19);
const bar = candle => ({...candle, time: candle.timestamp / 1000});

if (!library) status.textContent = "The chart library could not load.";
else if (!["setup","trade"].includes(kind) || !id) status.textContent = "Chart record is missing.";
else start();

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
    rightPriceScale:{borderColor:"#344458"},
    timeScale:{timeVisible:true, secondsVisible:false, borderColor:"#344458"},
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
  let lines = [], zones = [], frame;
  let entry, firstTarget, lastTarget, initial, positionStart;
  let stream, streamSymbol, feedFresh=false, lastTick=null, liveFrame=0;
  function showFeed(){
    if(!state?.active) return;
    status.textContent = !live ? 'Waiting for current Toobit candle…' : feedFresh ? 'LIVE · Toobit last price' : 'STALE · last candle retained';
  }
  function closeFeed(){
    stream?.close(); stream=null; streamSymbol=null; feedFresh=false; lastTick=null;
    cancelAnimationFrame(liveFrame); liveFrame=0;
  }
  function drawTick(){
    liveFrame=0;
    if(!state?.active || !live || !lastTick || !feedFresh) return;
    if(time(lastTick.stamp)!==live.time) return; // wait for authoritative open at rollover
    live={...live,high:Math.max(live.high,lastTick.high),low:Math.min(live.low,lastTick.low),close:lastTick.price};
    candles.update(live); redraw(); showFeed();
  }
  function connectFeed(){
    if(!state?.active || document.hidden){closeFeed();return;}
    if(stream && streamSymbol===state.symbol)return;
    closeFeed(); streamSymbol=state.symbol;
    const source=new EventSource('/api/market/prices/stream?symbols='+encodeURIComponent(streamSymbol));
    stream=source;
    source.onmessage=e=>{
      if(stream!==source)return;
      try{
        const frame=JSON.parse(e.data), quote=frame.quotes?.[streamSymbol];
        if(!frame.connected || quote===null){feedFresh=false;showFeed();return;}
        if(!Array.isArray(quote))return;
        const [price,venue,received]=quote, stamp=venue??received;
        if(!known(price)||price<=0||!known(stamp)||!known(frame.sent_ms)||stamp>frame.sent_ms||frame.sent_ms-stamp>10000)return;
        if(lastTick && stamp<lastTick.stamp)return;
        const same=lastTick && time(lastTick.stamp)===time(stamp);
        lastTick={price,stamp,received,high:same?Math.max(lastTick.high,price):price,low:same?Math.min(lastTick.low,price):price};
        feedFresh=true;
        if(!liveFrame)liveFrame=requestAnimationFrame(drawTick);
        showFeed();
      }catch{feedFresh=false;showFeed();}
    };
    source.onerror=()=>{if(stream===source){feedFresh=false;showFeed();}};
  }

  function redraw() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      const ratio = devicePixelRatio;
      const width = chart.timeScale().width(), height = chart.paneSize().height;
      canvas.width = width * ratio;
      canvas.height = height * ratio;
      canvas.style.width = width + "px";
      canvas.style.height = height + "px";
      const ctx = canvas.getContext("2d");
      ctx.scale(ratio, ratio);
      for (const zone of zones) {
        const {from, to, upper, lower, color} = zone;
        const x1 = chart.timeScale().timeToCoordinate(from);
        const x2 = chart.timeScale().timeToCoordinate(to);
        const y1 = candles.priceToCoordinate(upper), y2 = candles.priceToCoordinate(lower);
        if ([x1,x2,y1,y2].every(known)) {
          ctx.fillStyle = color;
          ctx.fillRect(x1, Math.min(y1,y2), Math.max(2,x2-x1), Math.abs(y2-y1));
        }
      }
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
    const price = format.formatter;
    candles.applyOptions({priceFormat:format});
    element("title").textContent = state.symbol + " · " + state.direction;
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
    markers.setMarkers(plotted.sort((a,b) => a.time-b.time));
    if (state.trade_id) {
      const item = document.createElement("a");
      item.href = "/chart?" + new URLSearchParams({kind:"trade", id:state.trade_id, interval});
      item.textContent = "Open linked trade chart";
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
        if (!document.hidden && !finished) timer = setTimeout(poll, 5000);
      }
    }
  });

  function selectInterval() {
    suspend();
    request = null;
    interval = selector.value;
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
    if (document.hidden || finished || request) return;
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
        if (!document.hidden && !finished) timer = setTimeout(poll, 5000);
      }
    }
  }

  selector.addEventListener("change", selectInterval);
  if (Object.hasOwn(durations,query.get("interval"))) {
    selector.value = interval = query.get("interval");
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) suspend();
    else poll();
  });
  window.addEventListener("pagehide",suspend);
  window.addEventListener("pageshow",poll);
  poll();
}
