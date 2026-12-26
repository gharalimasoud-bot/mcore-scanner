"""Read-only ledger analytics. Single native worker, separate atomic snapshots."""
from collections import defaultdict
from contextlib import closing
import json
import logging
import math
import queue
import sqlite3
import threading
import time

from app.core import database

_sink = None


def snapshot():
    return database.DB_PATH.with_suffix(".lab.json")


def read(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def observe(rows, key, stamp, net, opening=False):
    if not math.isfinite(net):
        return
    row = rows.setdefault(key, dict(first=stamp, last=-1, high=net, low=net,
                                    n=0, opening=opening))
    if stamp <= row["last"]:
        return
    row.update(high=max(row["high"], net), low=min(row["low"], net),
               last=stamp, n=row["n"]+1)


def collect(path, channel):
    rows = read(path)
    prior = set(rows)
    deadline = 0
    dirty = False
    while True:
        try:
            batch = channel.get_nowait()
        except queue.Empty:
            time.sleep(0.2)
            batch = ()
        for item in batch or ():
            if item[0] in prior:
                rows[item[0]]["opening"] = False
                prior.remove(item[0])
            observe(rows, *item)
            dirty = True
        if dirty and (batch is None or time.monotonic() >= deadline):
            try:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(rows, allow_nan=False))
                tmp.replace(path)
                dirty = False
            except OSError:
                logging.exception("Lab snapshot failed")
            deadline = time.monotonic()+2
        if batch is None:
            return


def start():
    global _sink
    channel = queue.SimpleQueue()
    worker = threading.Thread(target=collect, args=(snapshot(), channel), daemon=True)
    worker.start()
    _sink = channel, worker


def publish(batch):
    sink = _sink
    if batch and sink and sink[1].is_alive():
        sink[0].put(batch)


def stop():
    global _sink
    sink, _sink = _sink, None
    if sink:
        sink[0].put(None)
        sink[1].join(timeout=2)


def mean(values):
    values = [v for v in values if v is not None]
    return round(sum(values)/len(values), 4) if values else None


def band(x):
    if x is None:
        return "Unknown"
    base = int(x//10)*10
    return f"{base}–<{base+10}"


def details(raw):
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def report(db, marks):
    activation, recovered = {}, set()
    blocks = defaultdict(set)
    for e in db.execute("""SELECT * FROM v093_setup_events WHERE event_type IN
        ('TRADE_ACTIVATED','HISTORICAL_RECOVERY','ENTRY_REJECTED','SCORE_GATE_REJECTED',
        'OB_INVALIDATED','EXPIRED') ORDER BY id"""):
        ob, kind = e["ob_id"], e["event_type"]
        d = details(e["details_json"])
        if kind == "TRADE_ACTIVATED":
            activation.setdefault((ob, d.get("trade_id")), d)
        elif kind == "HISTORICAL_RECOVERY":
            recovered.add(ob)
        else:
            phase = "Temporary" if kind == "ENTRY_REJECTED" else "Terminal"
            reason = str(d.get("reason") or kind)
            blocks[phase, reason].add((ob, e["timestamp_ms"]))
    tp = {r[0] for r in db.execute("SELECT trade_id FROM v093_trade_events WHERE event_type='TP1'")}
    scores, targets, exits = (defaultdict(list) for _ in range(3))
    closed = 0
    for t in db.execute("SELECT * FROM v093_trades WHERE closed_at_ms IS NOT NULL AND status!='ACTIVE'"):
        closed += 1
        key, ob = t["trade_id"], t["ob_id"]
        d = activation.get((ob, key), {})
        engine = d.get("target_engine") or "Unknown"
        cohort = f"{d.get('lab_revision','Unversioned')} / {engine}"
        if ob in recovered:
            cohort = "Recovered"
        if not d.get("lab_revision") or ob in recovered:
            cohort += " / "+key[:12]
        parts = d.get("target_details")
        first = parts[0] if isinstance(parts,list) and parts and isinstance(parts[0],dict) else {}
        method = d.get("target_method") or first.get("method")
        if method not in ("STRUCTURAL","PROJECTED","VOLATILITY","LEGACY"):
            method = "LEGACY" if engine == "LEGACY" else "Unknown"
        direction, order = t["direction_score"], t["entry_ob_score"]
        if not d or ob in recovered:
            direction = order = None
        total = direction+order if None not in (direction,order) else None
        net = t["realized_pnl"]
        for label, value in (("Direction",direction),("OB",order),("Combined",total)):
            scores[cohort,label,band(value)].append(net)
        targets[cohort,method].append((net,key in tp,(t["closed_at_ms"]-t["opened_at_ms"])/60000))
        m = marks.get(key)
        coverage = "Missing"
        if m:
            coverage = ("Open → close" if m["opening"] and m["first"] == t["opened_at_ms"]
                        and m["last"] == t["closed_at_ms"] else "Partial")
        exits[cohort,coverage].append(m)

    def stats(p):
        return [len(p),mean([100*(v>0) for v in p]),round(sum(p),4)]
    score = [[*k,*stats(p),mean(p)] for k,p in sorted(scores.items())]
    target = [[*k,*stats([v[0] for v in rows]),mean([100*v[1] for v in rows]),
               mean([v[2] for v in rows])] for k,rows in sorted(targets.items())]
    excursion = [[*k,len(rows),sum(m["n"] for m in rows if m),
                  mean([m["high"] for m in rows if m]),mean([m["low"] for m in rows if m])]
                 for k,rows in sorted(exits.items())]
    entered = {r[0] for r in db.execute("SELECT ob_id FROM v093_trades")}
    missed, unique = [], set()
    for k,events in sorted(blocks.items()):
        ids = {ob for ob,_ in events}
        unique.update(ids)
        missed.append([*k,len(events),len(ids),len(ids-entered)])
    from app.trading.target_audit import read_plan
    plans=[]
    for trade in db.execute("""SELECT trade_id,ob_id,symbol,status,targets_json,target_index
            FROM v093_trades ORDER BY status='ACTIVE' DESC,opened_at_ms DESC"""):
        plans.append(dict(trade_id=trade["trade_id"],symbol=trade["symbol"],status=trade["status"],
                          targets=json.loads(trade["targets_json"]),target_index=trade["target_index"],
                          **read_plan(db,trade)))
    return dict(plans=plans,closed=closed,score=score,target=target,exit=excursion,missed=missed,
                setups=len(unique),unentered=len(unique-entered))


def load():
    with closing(sqlite3.connect(database.DB_PATH.as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        marks = read(snapshot())
        # Original lifetime extrema may postdate an earlier reconstructed exit.
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='half_r_replay_v1'").fetchone():
            for (key,) in db.execute("SELECT trade_id FROM half_r_replay_v1 WHERE result='exit'"):
                marks.pop(key,None)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='ob_edge_replay_v982'").fetchone():
            for (key,) in db.execute("SELECT trade_id FROM ob_edge_replay_v982 WHERE result='estimated_exit'"):
                marks.pop(key,None)
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='profit_lock_replay'").fetchone():
            for (key,) in db.execute("SELECT trade_id FROM profit_lock_replay WHERE result IN ('live_exit','confirmed_exit')"):
                marks.pop(key,None)
        return report(db, marks)
