#!/usr/bin/env bash
set -euo pipefail

[[ $(id -u) == 0 ]]
paper=$(cd -- "$(dirname -- "$0")" && pwd)
root=$(systemctl show mcore-v097-feed.service -p WorkingDirectory --value)
[[ "$root" =~ ^/home/mcore/[A-Za-z0-9._/-]+$ ]]
systemctl is-active --quiet mcore-v097-feed.service
install -d -m 755 /opt/mcore-v097-backup
install -m 644 "$paper/shared/"{backup,storage}.py /opt/mcore-v097-backup/
install -d -m 700 -o mcore -g mcore /var/backups/mcore-v097
unit=/etc/systemd/system/mcore-v097-backup
cat > "$unit.service" <<EOF
[Unit]
Description=M-CORE v0.97 verified SQLite backup

[Service]
Type=oneshot
User=mcore
Group=mcore
ExecStart=/home/mcore/M-CORE/.venv/bin/python /opt/mcore-v097-backup/backup.py --root $root --destination /var/backups/mcore-v097
TimeoutStartSec=10min
UMask=0077
Nice=10
IOSchedulingClass=idle
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/var/backups/mcore-v097 $root
PrivateTmp=yes
Environment=PYTHONDONTWRITEBYTECODE=1
EOF
cat > "$unit.timer" <<'EOF'
[Unit]
Description=Schedule M-CORE v0.97 recovery sets

[Timer]
OnCalendar=*-*-* 00/6:25:00
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemd-analyze verify "$unit.service" "$unit.timer"
systemctl daemon-reload
systemctl start mcore-v097-backup.service
systemctl enable --now mcore-v097-backup.timer
