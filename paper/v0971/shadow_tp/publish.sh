set -eu
cd /opt/mcore-tp-shadow
backup=$(mktemp -d /opt/tp-dashboard.XXXXXXXX)
echo "$backup"
site=/etc/nginx/sites-enabled/m-edge
cp -L "$site" "$backup/nginx"
for mode in paper demo; do
 app=/opt/mcore-v0980-native
 if [ "$mode" = demo ]; then app=/opt/mcore-sim984; fi
 file=$app/app/web/index.html
 cp -p "$file" "$backup/$mode.html"
 cp -p "$file" "$file.new"
 python3 panel.py "$file.new"
 mv "$file.new" "$file"
 cat > /etc/nginx/snippets/tp-shadow-$mode.conf <<END
location = /tp-shadow-$mode.json {
    auth_basic off;
    alias /var/lib/mcore-tp-$mode/status.json;
    disable_symlinks on;
    add_header Cache-Control "no-store";
    default_type application/json;
    limit_except GET { deny all; }
}
END
done
if ! grep -q 'tp-shadow-.*conf' "$site"; then
 sed -i --follow-symlinks '/location = \/live983-status.json/i\    include /etc/nginx/snippets/tp-shadow-*.conf;' "$site"
fi
if ! nginx -t; then
 cat "$backup/nginx" > "$site"
 exit 1
fi
systemctl reload nginx
