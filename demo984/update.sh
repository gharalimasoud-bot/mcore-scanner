#!/bin/bash
# Apply only to the initial v0.984 simulation install.
set -euo pipefail
target=/opt/mcore-sim984
service=/etc/systemd/system/mcore-sim984.service
test -f /etc/mcore-live983/KILL
test -f "$target/data/simulation.db"
py=/opt/mcore-v0980/.venv/bin/python
"$py" -B demo984/build.py trial
(cd trial && "$py" -B ../demo984/checks.py)
"$py" -B demo984/build.py release
b=$(mktemp -d /var/backups/sim984-update.XXXXXXXX)
echo "$b"
cp -a "$target/app" "$service" "$b"
cp -p "$target/public_bars.py" "$b/" 2>/dev/null || true
cp -p /etc/systemd/system/mcore-public984.service "$b/" 2>/dev/null || true
python3 - "$b" <<'PY'
import sqlite3,sys
d=sqlite3.connect(sys.argv[1]+'/simulation.db')
sqlite3.connect('file:/opt/mcore-sim984/data/simulation.db?mode=ro',uri=True).backup(d,pages=256)
assert d.execute('pragma integrity_check').fetchone()==('ok',)
print('preserved',d.execute('select count(*) from v093_trades').fetchone())
PY
rollback(){
 trap - EXIT
 cp -a "$b/app/." "$target/app/"
 cp "$b/mcore-sim984.service" "$service"
 if test -f "$b/public_bars.py";then
  cp "$b/public_bars.py" "$target/"
  cp "$b/mcore-public984.service" /etc/systemd/system/
 fi
 systemctl daemon-reload
 systemctl restart mcore-sim984
}
trap rollback EXIT
install -m644 demo984/public_bars.py "$target/"
install -m644 demo984/mcore-public984.service /etc/systemd/system/
if ! grep -q '^Wants=mcore-public984' "$service"; then
 sed -i '/^After=network-online.target/a Wants=mcore-public984.service\nAfter=mcore-public984.service' "$service"
fi
systemctl daemon-reload
systemctl restart mcore-public984
for i in {1..15};do test -s /run/mcore-public984/bars.json && break; sleep 1; done
python3 -c 'import json; d=json.load(open("/run/mcore-public984/bars.json")); print({k:len(v) for k,v in d.items()}); assert len(d["15m"])>400'
cp -a release/app/. "$target/app/"
chmod -R a+rX "$target/app"
systemctl restart mcore-sim984
for i in {1..40};do
 if curl -sf http://127.0.0.1:8194/api/demo-costs |grep -q '"spec_ms":[1-9]';then break;fi
 sleep 1
done
curl -fsS https://65.109.213.125/demo/api/demo-costs |grep '"spec_ms":[1-9]'
test -f /etc/mcore-live983/KILL
diff -qr --exclude=__pycache__ release/app "$target/app"
trap - EXIT
