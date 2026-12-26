"""Low-priority online Demo backup, restore verification and bounded retention."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing

DATA = Path('/opt/mcore-sim984/data')
BASE = Path('/var/backups/mcore-sim984')
FILES = ('simulation.db', 'simulation.retired.sqlite3')
GIB = 1024**3


def keep_dates(days):
    keep = set()
    for key, limit in ((lambda x:x,7), (lambda x:x.isocalendar()[:2],4),
                       (lambda x:(x.year,x.month),3)):
        seen = set()
        for day in sorted(days,reverse=True):
            if key(day) not in seen:
                keep.add(day)
                seen.add(key(day))
                if len(seen)==limit:
                    break
    return keep


def checksum(p):
    with p.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def sync(p):
    fd = os.open(p,os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def copy(src,dst):
    wal=Path(str(src)+'-wal')
    deadline=time.monotonic()+80
    def limit(status,left,total):
        if time.monotonic()>deadline or (wal.exists() and wal.stat().st_size>128*1024**2):
            raise TimeoutError('snapshot aborted to bound WAL growth')
    with closing(sqlite3.connect(src.as_uri()+'?mode=ro',uri=True,timeout=.5)) as db, closing(sqlite3.connect(dst)) as out:
        db.execute('BEGIN')
        db.execute('select rootpage from sqlite_schema limit 1').fetchone()
        db.backup(out,pages=256,progress=limit,sleep=.03)
        db.rollback()
        out.execute('pragma journal_mode=delete')


def verify(bundle,scratch):
    meta=json.loads((bundle/'manifest.json').read_text())
    for name in FILES:
        z=bundle/(name+'.zst')
        if checksum(z)!=meta['sha256'][name]:
            raise ValueError('checksum mismatch')
        raw=scratch/name
        subprocess.run(['zstd','-qd',z,'-o',raw],check=True)
        with closing(sqlite3.connect(raw.as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
            if db.execute('pragma integrity_check').fetchall()!=[('ok',)]:
                raise ValueError('restore failed')
            cols=['native_retired_ob']
            if name==FILES[0]:
                cols+=['v093_trades','v093_trade_events','v093_equity_snapshots','demo_attempts',
                       'demo_funding','demo_orders','candles','ob_setups','trading_meta']
            for table in cols:
                meta[name+':'+table]=db.execute('select count(*) from '+table).fetchone()[0]
            if name==FILES[1]:
                db.execute("attach database ? as maincopy",((scratch/FILES[0]).as_uri()+'?mode=ro&immutable=1',))
                for a,b in [('main','maincopy'),('maincopy','main')]:
                    if db.execute(f'select ob_id from {a}.native_retired_ob except select ob_id from {b}.native_retired_ob limit 1').fetchone():
                        raise ValueError('inconsistent retired OB journal, retry later')
    return meta


def prune(root):
    bundles={}
    for folder in root.glob('????-??-??'):
        if folder.is_symlink() or not folder.is_dir():continue
        try:
            day=dt.date.fromisoformat(folder.name)
            meta=json.loads((folder/'manifest.json').read_text())
            if meta['day']==folder.name and meta.get('verified') is True:
                bundles[day]=folder
        except (ValueError,KeyError,OSError):
            continue
    for day in bundles.keys()-keep_dates(bundles):
        shutil.rmtree(bundles[day])


def backup(data=DATA,root=BASE):
    os.umask(0o077)
    root.mkdir(exist_ok=True,parents=True,mode=0o700)
    day=dt.datetime.now(dt.timezone.utc).date().isoformat()
    dest=root/day
    if dest.exists():
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            verify(dest,Path(tmp))
        print('existing backup verified',day)
        return
    if shutil.disk_usage(root).free < 3*sum((data/x).stat().st_size for x in FILES)+4*GIB:
        raise OSError('low space, preserving old backups')
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        tmp=Path(tmp)
        stage=tmp/'archive'
        stage.mkdir()
        meta={'day':day,'utc':dt.datetime.now(dt.timezone.utc).isoformat(),'sha256':{}}
        for name in FILES:
            copy(data/name,tmp/name)
        for name in FILES:
            z=stage/(name+'.zst')
            subprocess.run(['zstd','-q','-2','-T1',tmp/name,'-o',z],check=True)
            sync(z)
            meta['sha256'][name]=checksum(z)
            (tmp/name).unlink()
        manifest=stage/'manifest.json'
        manifest.write_text(json.dumps(meta))
        meta=verify(stage,tmp)
        meta['verified']=True
        manifest.write_text(json.dumps(meta,indent=2))
        sync(manifest)
        sync(stage)
        stage.rename(dest)
        sync(root)
    prune(root)
    print('restored and verified',day,meta['simulation.db:v093_trades'],'trades')


if __name__=='__main__':
    backup()
