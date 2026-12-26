#!/bin/bash
# Run as root on the existing demo host from demo984/ops.
set -euo pipefail
test -f /etc/mcore-live983/KILL
test -s /opt/mcore-sim984/data/simulation.retired.sqlite3
systemctl is-active --quiet mcore-sim984
command -v zstd >/dev/null
python3 -B -m unittest test_ops
install -d -m755 /usr/local/lib/mcore-sim984
install -d -m700 -o mcore-sim984 /var/backups/mcore-sim984
install -m644 maintain.py archive.py observe.py quotes.py /usr/local/lib/mcore-sim984/
install -m644 mcore-*.service mcore-*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl start mcore-sim984-backup.service
systemctl enable --now mcore-monitor984.timer mcore-sim984-backup.timer mcore-sim984-archive.timer
systemctl start mcore-monitor984.service
runuser -u mcore-sim984 -- /usr/bin/python3 -IB /usr/local/lib/mcore-sim984/quotes.py install
