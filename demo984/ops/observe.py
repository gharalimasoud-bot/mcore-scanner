"""One sample per minute. Store only aggregate timings and OS counters."""
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import time
import urllib.request

ROOT=Path('/var/lib/mcore-monitor984')
BACKUPS=Path('/var/backups/mcore-sim984')
DAY=86400
SERVICES={'paper':('mcore-v0980-native',8000),'demo':('mcore-sim984',8194)}
GET=urllib.request.build_opener(urllib.request.ProxyHandler({}))


def sample():
    stamp=int(time.time())
    cpu=list(map(int,Path('/proc/stat').read_text().splitlines()[0].split()[1:9]))
    mem=next(int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:'))
    raw=dict(cpu=sum(cpu),busy=sum(cpu)-cpu[3]-cpu[4],wait=cpu[4],
             written=int(Path('/sys/block/sda/stat').read_text().split()[6])*512)
    data=dict(t=stamp,available_mb=mem//1024,free_gb=round(shutil.disk_usage('/opt').free/1024**3,3),
              load=os.getloadavg()[0],raw=raw)
    for name,(unit,port) in SERVICES.items():
        try:
            group=Path('/sys/fs/cgroup/system.slice')/(unit+'.service')
            stats=dict(x.split() for x in (group/'cpu.stat').read_text().splitlines())
            raw[name]=int(stats['usage_usec'])
            raw[name+'_throttled_us']=int(stats.get('throttled_usec',0))
            data[name+'_mb']=int((group/'memory.current').read_text())//2**20
            db=Path('/opt')/unit/'data'/('simulation.db' if name=='demo' else 'mcore-v0980-native.db')
            data[name+'_db_mb']=round(db.stat().st_size/2**20,2)
            wal=Path(str(db)+'-wal')
            data[name+'_wal_mb']=round(wal.stat().st_size/2**20,2) if wal.exists() else 0
            with GET.open(f'http://127.0.0.1:{port}/api/engine/status',timeout=2) as res:
                d=json.load(res)
            data[name+'_online']=int(d['websocket_connected'] and not d['websocket_stale'])
            for k in ('execution_errors','execution_expired_messages','execution_backpressure','websocket_reconnects','execution_messages'):
                raw[name+'_'+k]=d[k]
            raw[name+'_snapshot_errors']=d['book_coverage']['snapshot_errors']
            for metric,label in [('book_receipt_to_done_ms','process'),('book_venue_to_receipt_ms','feed'),
                                 ('receipt_to_cache_ms','cache'),('quote_write_ms','write'),('execution_queue_ms','queue')]:
                for pct in ('p95','p99'):
                    data[name+'_'+label+'_'+pct]=d['performance'].get(metric,{}).get(pct)
        except Exception as e:
            data[name+'_online']=0
            print(name,type(e).__name__)
    backups=sorted(BACKUPS.glob('????-??-??/manifest.json'))
    data['backup_h']=round((stamp-backups[-1].stat().st_mtime)/3600,2) if backups else None
    return data


def aggregate(rows):
    result={'first':rows[0]['t'],'last':rows[-1]['t'],'samples':len(rows)}
    for k in set().union(*(r.keys() for r in rows))-{'raw','t'}:
        seq=[r[k] for r in rows if isinstance(r.get(k),(float,int))]
        if seq:result[k]=dict(mean=round(sum(seq)/len(seq),3),min=min(seq),max=max(seq),last=seq[-1])
    return result


def delta(a,b):
    old,new=a['raw'],b['raw']
    elapsed=b['t']-a['t']
    if not 0<elapsed<180 or new['cpu']<=old['cpu']:return
    for k,x in new.items():
        if k not in old or x<old[k]:continue
        diff=x-old[k]
        if k in ('busy','wait'):b[k+'_pct']=round(100*diff/(new['cpu']-old['cpu']),2)
        elif k=='written':b['disk_mib_s']=round(diff/elapsed/2**20,3)
        elif k in SERVICES:b[k+'_cpu_pct']=round(diff/elapsed/10000/os.cpu_count(),2)
        elif k!='cpu':b[k+'_delta']=diff


def run():
    data=sample()
    now=data['t']
    day=dt.datetime.fromtimestamp(now,dt.timezone.utc).date()
    rows=[]
    for p in sorted(ROOT.glob('????-??-??.jsonl')):
        if p.stat().st_mtime<now-8*DAY:
            p.unlink()
            continue
        if p.stat().st_mtime<now-DAY:continue
        for line in p.read_text().splitlines():
            try:r=json.loads(line)
            except ValueError:continue
            if r['t']>=now-DAY:rows.append(r)
    if rows:delta(rows[-1],data)
    with (ROOT/(day.isoformat()+'.jsonl')).open('a') as f:
        f.write(json.dumps(data)+'\n')
    summary=aggregate(rows+[data])
    tmp=ROOT/'summary.tmp'
    tmp.write_text(json.dumps(summary,indent=2))
    tmp.replace(ROOT/'last24h.json')
    alerts=[]
    if data['free_gb']<6 or data['available_mb']<500:alerts.append('storage or memory low')
    if data['backup_h'] is None or data['backup_h']>30:alerts.append('backup overdue')
    for s in SERVICES:
        if not data.get(s+'_online'):alerts.append(s+' feed unavailable')
        if data.get(s+'_execution_errors_delta') or data.get(s+'_execution_expired_messages_delta'):
            alerts.append(s+' execution error or expired event')
        if (data.get(s+'_process_p99') or 0)>100:alerts.append(s+' internal p99 exceeds 100ms')
        if data.get(s+'_wal_mb',0)>128:alerts.append(s+' WAL exceeds 128MiB')
    if alerts:print('<4>'+'; '.join(alerts))


if __name__=='__main__':run()
