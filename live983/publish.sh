set -eu
cd /opt/mcore-live983
site=/etc/nginx/sites-available/m-edge
page=/opt/mcore-v0980-native/app/web/index.html
echo "b6e2ddef97c766fc7b2e04f16f9c657659b231e346ea509ed3f2b2f56be4faeb  $page"|sha256sum -c -
test -f /etc/mcore-live983/KILL
test -s /var/lib/mcore-shadow983/public/status.json
b=/var/backups/mcore-pre983.S3LaJkc1
cp -p "$site" "$b/site"
cp -p "$page" "$b/index.html"
rollback(){ cp -p "$b/site" "$site"; cp -p "$b/index.html" "$page"; nginx -t && systemctl reload nginx; }
trap rollback EXIT
python3 - "$site" <<'PY'
from pathlib import Path
import sys
p=Path(sys.argv[1])
s=p.read_text()
marker='    location = /api/engine/status {'
assert s.count(marker)==1 and 'live983-status' not in s
p.write_text(s.replace(marker,'''    location = /live983-status.json {
        auth_basic off;
        alias /var/lib/mcore-shadow983/public/status.json;
        disable_symlinks on;
        add_header Cache-Control "no-store";
        default_type application/json;
        limit_except GET { deny all; }
    }
'''+marker))
PY
nginx -t
systemctl reload nginx
sleep 1
curl -kfsS https://65.109.213.125/live983-status.json
install -m644 index.html "$page.tmp983"
mv "$page.tmp983" "$page"
curl -fsS localhost:8000/ | grep 'id="live983"' >/dev/null
trap - EXIT
systemctl is-active mcore-live983 mcore-v0980-native mcore-channel mcore-x
