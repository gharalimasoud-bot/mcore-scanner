"use strict";

const variants = ["main", "lab-a", "lab-b", "lab-c"];
const labels = {"main": "Main", "lab-a": "Lab A", "lab-b": "Lab B", "lab-c": "Lab C"};
const colors = {"main": "#7eb6ff", "lab-a": "#45d6a5", "lab-b": "#e9ab6a", "lab-c": "#c3a5ff"};
const descriptions = {"main": "v0.965 · DIR ≥65 · OB ≥65", "lab-a": "DIR ≥65 · OB >60",
  "lab-b": "DIR ≥70 · OB >65", "lab-c": "Variant B · DIR ≥70 · OB >60"};
const byId = id => document.getElementById(id);
const money = new Intl.NumberFormat("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const integer = new Intl.NumberFormat("en-US");
const time = new Intl.DateTimeFormat(undefined, {dateStyle: "medium", timeStyle: "medium"});
const axisDate = new Intl.DateTimeFormat(undefined, {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"});
const price = new Intl.NumberFormat("en-US", {maximumSignificantDigits: 8, useGrouping: false});
const missing = "—";
const present = value => value !== null && value !== undefined;
const fmt = (value, formatter = money) => present(value) ? formatter.format(value) : missing;
const stamp = value => present(value) ? time.format(value) : missing;
const signed = new Set(["gross", "net", "unrealized", "net_return", "average_win", "average_loss", "realized_rr"]);
const primary = [["equity", "Equity"], ["balance", "Balance"], ["gross", "Gross realized PnL"],
  ["net", "Net realized PnL"], ["unrealized", "Unrealized PnL"], ["fees", "Total fees"],
  ["net_return", "Net return"], ["active", "Active trades"], ["closed", "Closed trades"]];
const performance = [["win_rate", "Win rate"], ["profit_factor", "Profit factor"], ["drawdown", "Maximum drawdown"],
  ["average_win", "Average win"], ["average_loss", "Average loss"], ["realized_rr", "Realized RR"]];
const state = {variant: "all", tab: "overview", page: 1, packet: null, request: 0, etags: new Map()};
const selected = () => state.variant === "all" ? variants : [state.variant];
const el = (tag, cls, txt) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (present(txt)) node.textContent = txt;
  return node;
};

function mark(node, text, value) {
  node.textContent = text;
  node.classList.toggle("missing", text === missing);
  node.classList.toggle("positive", typeof value === "number" && value > 0);
  node.classList.toggle("negative", typeof value === "number" && value < 0);
}

function variantPanel(variant, withMetrics, defs) {
  const panel = el("article", "panel");
  panel.dataset.variant = variant;
  const header = el("div", "variant-head");
  const block = el("div");
  const title = el("h3", "variant-id");
  title.append(el("span", "swatch"), document.createTextNode(labels[variant]));
  block.append(title, el("p", "label", descriptions[variant]));
  const status = el("span", "engine", "Waiting");
  header.append(block, status);
  panel.append(header);
  if (!withMetrics) {
    const rows = el("div", "rows");
    panel.append(rows);
    return {panel, status, rows};
  }
  const metrics = el("dl", "metrics"), fields = {};
  for (const [key, label] of defs) {
    const item = el("div", key === "equity" || key === "balance" ? "primary" : "");
    const value = el("dd", "missing", missing);
    fields[key] = value;
    item.append(el("dt", "", label), value);
    metrics.append(item);
  }
  panel.append(metrics);
  return {panel, status, fields};
}

const panels = {};
for (const [id, defs] of Object.entries({summary: [...primary, ...performance], "performance-grid": performance,
  "signals-grid": null, "active-grid": null})) {
  panels[id] = Object.fromEntries(variants.map(v => {
    const item = variantPanel(v, Boolean(defs), defs);
    byId(id).append(item.panel);
    return [v, item];
  }));
}

function fieldsFor(item, kind) {
  if (kind === "signals") return [
    ["Status", item.status?.replaceAll("_", " ")], ["OB score", fmt(item.score)],
    ["Direction score", fmt(item.direction_score)], ["Planned entry", fmt(item.entry, price)],
    ["OB low", fmt(item.ob_low, price)], ["OB high", fmt(item.ob_high, price)],
    ["Created", stamp(item.created_at_ms)], ["Expires", stamp(item.expires_at_ms)],
    ["5m confirmed", stamp(item.five_min_confirmed_at_ms)], ["1m breakout", stamp(item.breakout_close_ms)]
  ];
  return [
    ["Status", item.status?.replaceAll("_", " ")], ["Opened", stamp(item.opened_at_ms)],
    ["Closed", stamp(item.closed_at_ms)], ["Fill price", fmt(item.entry_price, price)],
    ["Current mark", fmt(item.mark, price)], ["Stop", fmt(item.stop_loss, price)],
    ["Margin (USDT)", fmt(item.margin_usd)], ["Unrealized", fmt(item.unrealized)],
    ["Gross realized", fmt(item.gross)], ["Net realized", fmt(item.net)],
    ["Entry fee", fmt(item.entry_fee)], ["Exit fees", fmt(item.exit_fees)],
    ["Total fees", fmt(item.fees)], ["Realized RR", fmt(item.rr)],
    ["Targets reached", fmt(item.target_index, integer)], ["Swing cycle", fmt(item.cycle_number, integer)],
    ["Target prices", item.targets?.map(v => fmt(v, price)).join(" · ") || missing],
    ["Accounting", item.accounting_complete ? "Reconciled" : "Incomplete"]
  ];
}

function patchRows(host, rows, kind, message) {
  const keys = new Map(Array.from(host.querySelectorAll("details"), node => [node.dataset.key, node]));
  let empty = host.querySelector(".empty");
  if (!empty) { empty = el("div", "empty"); host.append(empty); }
  empty.hidden = rows.length > 0;
  empty.textContent = message;
  let previous = empty;
  for (const item of rows) {
    const key = (item.variant || "") + item.id;
    let node = keys.get(key);
    if (!node) {
      node = el("details");
      node.dataset.key = key;
      const title = el("summary");
      title.append(el("span", "symbol"), el("span", "secondary"), el("span", "money"));
      const details = el("div", "row-detail");
      details.append(el("dl"), el("pre"));
      node.append(title, details);
    }
    keys.delete(key);
    const [sym, side, result] = node.querySelector("summary").children;
    sym.textContent = (item.variant ? labels[item.variant] + " · " : "") + item.symbol.replace("-SWAP-USDT", "");
    side.textContent = kind === "signals" ? item.direction + " · " + (item.status === "WAITING_5M_CONFIRMATION" ? "5m" : "1m") : item.direction;
    const value = kind === "signals" ? item.score : kind === "active" ? item.unrealized : item.net;
    mark(result, fmt(value), kind === "signals" ? null : value);
    if (previous.nextElementSibling !== node) previous.after(node);
    previous = node;
    if (node.open) fillDetails(node, item, kind);
    node.ontoggle = () => { if (node.open) fillDetails(node, item, kind); };
  }
  for (const node of keys.values()) node.remove();
}

function fillDetails(node, item, kind) {
  const dl = node.querySelector("dl"), log = node.querySelector("pre");
  const fields = fieldsFor(item, kind);
  while (dl.children.length < fields.length) {
    const cell = el("div");
    cell.append(el("dt"), el("dd"));
    dl.append(cell);
  }
  for (const [i, [key, value]] of fields.entries()) {
    const [dt, dd] = dl.children[i].children;
    if (dt.textContent !== key) dt.textContent = key;
    const next = value ?? missing;
    if (dd.textContent !== next) dd.textContent = next;
  }
  log.hidden = !item.events?.length;
  const text = item.events?.map(e => [stamp(e.timestamp_ms), e.event_type, present(e.price) ? fmt(e.price, price) : "",
    present(e.pnl) ? fmt(e.pnl) + " USDT" : ""].filter(Boolean).join("  ")).join("\n") || "";
  if (log.textContent !== text) log.textContent = text;
}

function distribution(packet) {
  const host = byId("target-distribution");
  const keys = selected();
  const targets = [...new Set(keys.flatMap(v => Object.keys(packet.variants[v]?.targets || {}).map(Number)))].sort((a,b) => a-b);
  if (!targets.length) {
    host.replaceChildren(el("p", "empty", keys.some(v => packet.variants[v]?.targets) ?
      "No take-profit fills recorded yet." : "Target data is unavailable."));
    return;
  }
  const table = el("table"), head = el("thead"), row = el("tr"), body = el("tbody");
  for (const key of ["Target", ...keys]) row.append(el("th", "", key === "Target" ? key : labels[key]));
  head.append(row);
  const max = Math.max(1, ...keys.flatMap(v => Object.values(packet.variants[v]?.targets || {})));
  for (const n of targets) {
    const tr = el("tr");
    const heading = el("th", "", "TP" + n);
    if (keys.length) {
      heading.append(el("span", "cycle-caption", "Cycle " + Math.ceil(n / 4) + " · Target " + ((n - 1) % 4 + 1)));
    }
    tr.append(heading);
    for (const v of keys) {
      const account = packet.variants[v];
      const count = account?.targets && (account.targets[n] ?? 0);
      const td = el("td", present(count) ? "" : "missing", fmt(count, integer));
      if (present(count)) {
        const bar = el("span", "bar"), fill = el("span", "bar-fill");
        fill.dataset.variant = v;
        fill.style.width = (100 * count / max) + "%";
        bar.append(fill);
        td.append(bar);
        td.title = "Swing cycle " + Math.ceil(n / 4) + ", target " + ((n - 1) % 4 + 1);
      }
      tr.append(td);
    }
    body.append(tr);
  }
  table.append(head, body);
  host.replaceChildren(table);
}

function paint() {
  const packet = state.packet;
  if (!packet) return;
  const feed = packet.feed;
  for (const [id, value] of Object.entries({"feed-status": feed.status, "feed-sync": feed.sync,
    "feed-tick": stamp(feed.tick_at), "feed-update": stamp(packet.timestamp),
    "feed-sequence": fmt(feed.sequence, integer)})) byId(id).textContent = value;
  byId("feed-status").className = feed.status === "Live" ? "positive" : "caution";
  byId("feed-sync").className = feed.sync === "Synchronized" ? "positive" : "caution";
  for (const [section, group] of Object.entries(panels)) {
    for (const v of variants) {
      const item = group[v], account = packet.variants[v] || {};
      item.panel.hidden = !selected().includes(v);
      item.status.textContent = feed.engines[v]?.state || "Unknown";
      item.status.className = "engine " + (feed.engines[v]?.state === "Running" ? "positive" : "caution");
      for (const [key, node] of Object.entries(item.fields || {})) {
        const value = account.metrics?.[key];
        const pct = ["drawdown", "win_rate", "net_return"].includes(key);
        const text = key === "profit_factor" && account.metrics?.profit_factor_unbounded ? "∞" :
          fmt(value, ["active", "closed"].includes(key) ? integer : money) +
          (pct && present(value) ? "%" : "");
        mark(node, text, signed.has(key) ? value : null);
      }
      if (item.rows && (state.tab === "active" || state.tab === "signals")) {
        const kind = section === "signals-grid" ? "signals" : "active";
        patchRows(item.rows, account[kind] || [], kind, account.error ||
          (kind === "signals" ? "No pending signals." : "No active trades."));
      }
    }
  }
  if (state.tab === "performance") distribution(packet);
  if (state.tab === "overview") draw();
  const gaps = selected().filter(v => packet.variants[v]?.accounting_gaps || packet.variants[v]?.error);
  warning(gaps.length ? "Incomplete source data for " + gaps.join(", ") + ". Affected metrics show a dash." : "");
}

function warning(text) {
  const item = byId("connection");
  item.textContent = text;
  item.hidden = !text;
}

async function fetchJSON(url, useETag = true) {
  const headers = {};
  if (useETag && state.etags.has(url)) headers["If-None-Match"] = state.etags.get(url);
  const response = await fetch(url, {headers, signal: AbortSignal.timeout(8000)});
  if (response.status === 304) return null;
  if (!response.ok) throw new Error(String(response.status));
  if (useETag && response.headers.has("ETag")) state.etags.set(url, response.headers.get("ETag"));
  return response.json();
}

async function history(force = false) {
  if (state.tab !== "history") return;
  const request = ++state.request;
  try {
    const data = await fetchJSON("/comparison/api/history?variant=" + state.variant + "&page=" + state.page, !force);
    if (request !== state.request || state.tab !== "history" || !data) return;
    if (data.total > 0 && !data.rows.length && state.page > 1) {
      state.page = Math.ceil(data.total / data.page_size);
      return history(true);
    }
    const available = selected().every(v => data.available.includes(v));
    byId("history-count").textContent = available ? integer.format(data.total) + " records · Page " + data.page :
      "History is incomplete temporarily.";
    byId("history-prev").disabled = data.page <= 1;
    byId("history-next").disabled = data.page * data.page_size >= data.total;
    patchRows(byId("history-rows"), data.rows, "history", available ? "No closed trades." : "History is unavailable.");
  } catch {
    warning("History update failed. Showing the last received results.");
  }
}

async function refresh() {
  try {
    const packet = await fetchJSON("/comparison/api/state");
    if (packet) state.packet = packet;
    paint();
    await history();
  } catch {
    warning("Connection interrupted. Showing the last received results.");
  } finally {
    setTimeout(refresh, document.hidden ? 16000 : 6000);
  }
}

function showTab(tab) {
  state.tab = tab;
  state.page = 1;
  ++state.request;
  for (const button of byId("tabs").querySelectorAll("button")) {
    const match = button.dataset.tab === tab;
    button.setAttribute("aria-selected", match);
    button.tabIndex = match ? 0 : -1;
    byId(button.dataset.tab).hidden = !match;
  }
  paint();
  history(true);
}

byId("tabs").addEventListener("click", event => {
  if (event.target.dataset.tab) showTab(event.target.dataset.tab);
});
byId("tabs").addEventListener("keydown", event => {
  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
  event.preventDefault();
  const tabs = [...byId("tabs").querySelectorAll("button")];
  const index = tabs.findIndex(button => button.dataset.tab === state.tab);
  const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length-1 :
    (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
  showTab(tabs[next].dataset.tab);
  tabs[next].focus({preventScroll: true});
});
byId("variants").addEventListener("click", event => {
  const choice = event.target.dataset.choice;
  if (!choice) return;
  state.variant = choice;
  state.page = 1;
  for (const button of byId("variants").querySelectorAll("button")) button.setAttribute("aria-pressed", button.dataset.choice === choice);
  paint();
  history(true);
});
byId("history-prev").onclick = () => { state.page--; history(true); };
byId("history-next").onclick = () => { state.page++; history(true); };

const canvas = byId("equity-chart"), ctx = canvas.getContext("2d");
let graph = null;
function draw() {
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const dpr = devicePixelRatio || 1;
  const width = Math.round(rect.width * dpr), height = Math.round(rect.height * dpr);
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width; canvas.height = height;
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, rect.width, rect.height);
  ctx.font = "11px system-ui";
  const curves = selected().map(v => [v, state.packet?.variants[v]?.curve || []]);
  const legend = byId("chart-legend");
  legend.replaceChildren(...curves.map(([v, curve]) => {
    const label = el("span");
    label.dataset.variant = v;
    label.append(el("i", "swatch"), document.createTextNode(labels[v] + " · " + fmt(curve.at(-1)?.[1])));
    return label;
  }));
  const points = curves.flatMap(([, curve]) => curve.filter(([, value]) => present(value)));
  if (!points.length) {
    graph = null;
    ctx.fillStyle = "#9aabba";
    ctx.fillText("Equity history is unavailable.", 12, 30);
    return;
  }
  const left = 60, right = rect.width - 14, top = 14, bottom = rect.height - 34;
  const minTime = Math.min(...points.map(([t]) => t));
  const maxTime = Math.max(minTime + 60_000, ...points.map(([t]) => t));
  const low = Math.min(...points.map(([, v]) => v));
  const high = Math.max(...points.map(([, v]) => v));
  const pad = Math.max((high - low) * .09, 0.1);
  const yMin = low - pad, yMax = high + pad;
  const x = t => left + (t - minTime) / (maxTime - minTime) * (right - left);
  const y = v => bottom - (v - yMin) / (yMax - yMin) * (bottom - top);
  ctx.fillStyle = "#9aabba";
  ctx.strokeStyle = "#293747";
  for (let i = 0; i <= 4; i++) {
    const value = yMin + i * (yMax - yMin) / 4;
    ctx.beginPath(); ctx.moveTo(left, y(value)); ctx.lineTo(right, y(value)); ctx.stroke();
    ctx.textAlign = "right";
    ctx.fillText(fmt(value), left - 6, y(value) + 3);
  }
  const ticks = rect.width > 700 ? 4 : 2;
  for (let i = 0; i <= ticks; i++) {
    const at = minTime + (maxTime - minTime) * i / ticks;
    ctx.textAlign = i === 0 ? "left" : i === ticks ? "right" : "center";
    ctx.fillText(axisDate.format(at), x(at), bottom + 19);
  }
  for (const [variant, curve] of curves) {
    ctx.beginPath();
    ctx.strokeStyle = colors[variant];
    ctx.lineWidth = 2;
    ctx.setLineDash([[], [8, 4], [2, 4], [8, 4, 2, 4]][variants.indexOf(variant)]);
    let preceding = false;
    for (const [t, value] of curve) {
      if (!present(value)) { preceding = false; continue; }
      if (preceding) ctx.lineTo(x(t), y(value)); else ctx.moveTo(x(t), y(value));
      preceding = true;
    }
    ctx.stroke();
    const last = curve.at(-1);
    if (last && present(last[1])) {
      ctx.fillStyle = colors[variant]; ctx.beginPath(); ctx.arc(x(last[0]), y(last[1]), 3, 0, 2 * Math.PI); ctx.fill();
    }
  }
  ctx.setLineDash([]);
  graph = {curves, minTime, maxTime, left, right};
}

canvas.onpointermove = event => {
  if (!graph) return;
  const {minTime, maxTime, left, right, curves} = graph;
  const at = minTime + Math.max(0, Math.min(1, (event.offsetX - left) / (right - left))) * (maxTime - minTime);
  const readout = curves.map(([v, curve]) => {
    const point = curve.reduce((best,p) => best && Math.abs(best[0] - at) < Math.abs(p[0] - at) ? best : p, null);
    return v + "  " + fmt(point?.[1]);
  });
  const tip = byId("chart-tip");
  tip.textContent = [axisDate.format(at), ...readout].join("\n");
  tip.hidden = false;
};
canvas.onpointerleave = () => { byId("chart-tip").hidden = true; };
new ResizeObserver(() => { if (state.tab === "overview") draw(); }).observe(canvas);
showTab("overview");
refresh();
