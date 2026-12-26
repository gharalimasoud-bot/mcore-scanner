#!/bin/bash
set -euo pipefail
site=/etc/nginx/sites-available/m-edge
page=/opt/mcore-v0980-native/app/web/index.html
unit=mcore-sim984
target=/opt/$unit
sourceunit=mcore-v0980-native
test ! -e "$target"
test ! -e "/etc/systemd/system/$unit.service"
test -f /etc/mcore-live983/KILL
systemctl is-active --quiet "$sourceunit"
echo "a0fbb922b2a02a85cff7b2f784844fcd8f50d9c63ae97c955f1193d8aee4cce1  $page" | sha256sum -c -
! grep -q 'location .* /demo/' "$site" || exit 1
python3 -c 'import socket; socket.socket().bind(("127.0.0.1",8194))'
pid=$(systemctl show -p MainPID --value "$sourceunit")
py=$(tr '\0' '\n' < "/proc/$pid/cmdline"|head -1)
case "$py" in /*/python*) ;; *) echo 'Unrecognized Python executable'; exit 1;; esac
"$py" -B demo984/build.py trial
(cd trial && "$py" -B ../demo984/checks.py)
"$py" -B demo984/build.py release
backup=$(mktemp -d /var/backups/mcore984.XXXXXXXX)
echo "Rollback files: $backup"
cp -p "$site" "$backup/site"
cp -p "$page" "$backup/index.html"
cmp "$site" "$backup/site"
cmp "$page" "$backup/index.html"
id mcore-sim984 >/dev/null 2>&1 || useradd -r -M -s /usr/sbin/nologin mcore-sim984
rollback(){
 trap - EXIT
 cp -p "$backup/site" "$site"
 cp -p "$backup/index.html" "$page"
 nginx -t && systemctl reload nginx
 systemctl disable --now "$unit" || true
 echo "Dashboard restored; demo stopped. Inspect $target before retry."
}
trap rollback EXIT
install -d -m755 "$target"
cp -r release/app "$target/"
chmod -R a+rX "$target/app"
install -d -m700 -o mcore-sim984 "$target/data"
# Initialize a new schema and import public candle rows only, from a consistent read-only snapshot.
(
 cd "$target"
 MCORE_NATIVE_HOURLY=1 MCORE_NATIVE_ADMISSION=1 "$py" -B - <<'PYSEED'
from app.core.database import init_db, DB_PATH
import sqlite3,time
assert DB_PATH.name=='simulation.db' and not DB_PATH.exists()
init_db()
with sqlite3.connect(DB_PATH,uri=True) as db:
    db.execute("ATTACH DATABASE 'file:/opt/mcore-v0980-native/data/mcore-v0980-native.db?mode=ro' AS pub")
    for interval,period in [('15m',900000),('1h',3600000),('4h',14400000),('1d',86400000)]:
        db.execute("INSERT INTO main.candles SELECT * FROM pub.candles WHERE interval=? AND timestamp+?<=?",(interval,period,time.time_ns()//1000000))
    print('Public candles',db.execute("select count(*) from main.candles").fetchone())
    assert db.execute('pragma main.quick_check').fetchone()==('ok',)
PYSEED
 chown -R mcore-sim984 "$target/data"
)
cat > "/etc/systemd/system/$unit.service" <<EOF
[Unit]
Description=M-CORE simulated portfolio only
Wants=mcore-public984.service
After=network-online.target mcore-public984.service
[Service]
User=mcore-sim984
WorkingDirectory=$target
ExecStart=$py -B -m uvicorn app.main:app --host 127.0.0.1 --port 8194 --workers 1
Environment=MCORE_NATIVE_HOURLY=1 MCORE_NATIVE_ADMISSION=1 MCORE_TARGET_ENGINE=C2 OPENBLAS_NUM_THREADS=1
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
InaccessiblePaths=-/etc/credstore.encrypted -/opt/mcore-demo -/opt/mcore-v0980-native/data
ReadWritePaths=$target/data
Restart=on-failure
RestartSec=20
CPUQuota=85%
MemoryMax=1G
Nice=10
UMask=0077
[Install]
WantedBy=multi-user.target
EOF
install -m644 demo984/public_bars.py "$target/"
install -m644 demo984/mcore-public984.service /etc/systemd/system/
systemctl daemon-reload
systemctl start "$unit"
url=http://127.0.0.1:8194
for i in {1..60}; do
 if curl -fs "$url/api/demo-costs" | python3 -c 'import sys,json;sys.exit(0 if json.load(sys.stdin)["spec_ms"] else 1)' 2>/dev/null; then break; fi
 sleep 2
done
curl -fsS "$url/api/demo-costs" | python3 -c 'import json,sys; assert json.load(sys.stdin)["spec_ms"]'
curl -fsS "$url/api/v093/overview" > "$backup/initial.json"
curl -fsS "$url/api/v093/equity-history?hourly=true" > "$backup/markers.json"
python3 - "$backup/initial.json" <<'PYBAL'
import sys,json
d=json.load(open(sys.argv[1]))
assert d['initial_equity_usd']==d['equity_usd']==1000 and not d['closed_trades'] and not d['active_positions']
PYBAL
python3 - "$site" <<'PY'
from pathlib import Path
import sys
f=Path(sys.argv[1])
s=f.read_text()
key='    location = /api/engine/status {'
assert s.count(key)==1
f.write_text(s.replace(key,'''    location ^~ /demo/ {
        auth_basic off;
        proxy_pass http://127.0.0.1:8194/;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 1h;
        add_header Cache-Control "no-store";
        limit_except GET { deny all; }
    }
'''+key))
PY
nginx -t && systemctl reload nginx || exit 1
sleep 2
check(){ curl -fsS "https://65.109.213.125$1"; }
check /demo/ > "$backup/demo-check.html"
grep -q 'id="mode984"' "$backup/demo-check.html"
check /demo/api/demo-costs
check "/demo/api/v093/equity-history?hourly=true" | grep 'v0.984' > "$backup/marker-check.json"
cmp "$backup/index.html" "$page"
install -m644 release/paper.html "$page.new984"
mv "$page.new984" "$page"
check / > "$backup/paper-check.html"
grep -q 'id="mode984"' "$backup/paper-check.html"
systemctl is-active --quiet "$sourceunit"
systemctl is-active --quiet "$unit"
test -f /etc/mcore-live983/KILL
systemctl enable "$unit"
trap - EXIT
echo "Demo installed. Open https://65.109.213.125/demo/ . Market feed warm-up may still be in progress."
