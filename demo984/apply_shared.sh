#!/bin/bash
# Apply from a checked build. Does not write to the Paper tree or change nginx.
set -euo pipefail
dst=/opt/mcore-sim984
unit=/etc/systemd/system/mcore-sim984.service
test -f /etc/mcore-live983/KILL
test -f "$dst/data/simulation.db"
b=$(mktemp -d /var/backups/shared984.XXXXXXXX)
echo "$b"
cp -a "$unit" "$dst/app/web/index.html" "$b"
for f in common_feed.py shared_demo.py; do
 if test -f "$dst/$f";then cp -a "$dst/$f" "$b";fi
done
rollback(){
 trap - ERR
 cp -a "$b/mcore-sim984.service" "$unit"
 cp -a "$b/index.html" "$dst/app/web/"
 for f in common_feed.py shared_demo.py;do if test -f "$b/$f";then cp -a "$b/$f" "$dst";fi;done
 systemctl daemon-reload
 systemctl restart mcore-sim984
 exit 1
}
trap rollback ERR
install -m644 release/common_feed.py release/shared_demo.py "$dst/"
install -m644 mcore-input984.service /etc/systemd/system/
sed -i 's/uvicorn app.main:app/uvicorn shared_demo:app/' "$unit"
grep -q '^After=mcore-input984.service' "$unit" || sed -i '/^\[Unit\]/a Wants=mcore-input984.service\nAfter=mcore-input984.service' "$unit"
systemctl daemon-reload
systemctl restart mcore-input984
for i in {1..30}; do test -s /run/mcore-input984/signals.json && break; sleep 1; done
test -s /run/mcore-input984/signals.json
install -m644 release/app/web/index.html "$dst/app/web/index.html"
systemctl restart mcore-sim984
python3 -B - <<'PY'
import urllib.request,json,time
def get(path):
 return json.load(urllib.request.urlopen('http://127.0.0.1:8194/api/'+path,timeout=4))
for i in range(60):
 try:
  h=get('shared-input')
  if h['stamp'] and not h['difference'] and get('engine/status?compact=true')['websocket_connected'] and get('v093/setups')['count']==sum(sum(v.values()) for v in h['counts'].values()):
   print(h)
   break
 except Exception:pass
 time.sleep(1)
else:raise RuntimeError('No synchronized heartbeat')
PY
systemctl enable mcore-input984
trap - ERR
