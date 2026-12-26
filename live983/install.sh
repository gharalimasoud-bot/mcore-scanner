set -eu
cd /opt/mcore-live983
test ! -e /etc/systemd/system/mcore-live983.service
id mcore-shadow983 >/dev/null 2>&1 || useradd -r -M -s /usr/sbin/nologin mcore-shadow983
install -d -m755 /etc/mcore-live983
touch /etc/mcore-live983/KILL
install -d -m700 /etc/credstore.encrypted
install -d -m711 -o mcore-shadow983 /var/lib/mcore-shadow983
install -d -m755 -o mcore-shadow983 /var/lib/mcore-shadow983/public
install -m644 mcore-live983.service /etc/systemd/system/
systemctl daemon-reload
systemctl start mcore-live983
sleep 9
systemctl is-active mcore-live983
journalctl -u mcore-live983 -n10 --no-pager
cat /var/lib/mcore-shadow983/public/status.json
