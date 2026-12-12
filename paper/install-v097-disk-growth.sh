#!/usr/bin/env bash
set -euo pipefail

[[ $(id -u) == 0 ]]
paper=$(cd -- "$(dirname -- "$0")" && pwd)
root=$(systemctl show mcore-v097-feed.service -p WorkingDirectory --value)
[[ "$root" =~ ^/home/mcore/[A-Za-z0-9._/-]+$ ]]
[[ -f "$root/market.sqlite3" ]]
destination=/opt/mcore-v097-journal-archive
install -d -m 755 "$destination"
install -m 644 "$paper/shared/disk_growth.py" "$destination/"
unit=/etc/systemd/system/mcore-v097-disk-growth
cat > "$unit.service" <<EOF
[Unit]
Description=M-CORE v0.97 disk growth forecast

[Service]
Type=oneshot
User=mcore
Group=mcore
StateDirectory=mcore-v097-disk-growth
ExecStart=/usr/bin/python3 /opt/mcore-v097-journal-archive/disk_growth.py --journal $root/market.sqlite3 --state /var/lib/mcore-v097-disk-growth/samples.json
ProtectSystem=strict
NoNewPrivileges=yes
Nice=15
EOF
cat > "$unit.timer" <<'EOF'
[Unit]
Description=Sample M-CORE v0.97 disk growth hourly

[Timer]
OnCalendar=hourly
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemd-analyze verify "$unit.service" "$unit.timer"
systemctl daemon-reload
systemctl start mcore-v097-disk-growth.service
systemctl enable --now mcore-v097-disk-growth.timer
