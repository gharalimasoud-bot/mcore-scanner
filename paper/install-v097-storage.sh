#!/usr/bin/env bash
# Install the sidecar for the existing v0.97 release without restarting paper engines.
set -euo pipefail

[[ $(id -u) == 0 ]]
paper=$(cd -- "$(dirname -- "$0")" && pwd)
baseline=034bf144f7c30c3d6457198de5c4c06ab6bae9c6
root=$(systemctl show mcore-v097-feed.service -p WorkingDirectory --value)
[[ "$root" =~ ^/home/mcore/[A-Za-z0-9._/-]+$ ]]
[[ $(git -C "$root/src" -c safe.directory="$root/src" rev-parse HEAD) == "$baseline" ]]
systemctl is-active --quiet mcore-v097-feed.service
python=/home/mcore/M-CORE/.venv/bin/python
[[ -x "$python" ]]
unit=/etc/systemd/system/mcore-v097-storage.service
dropin="$unit.d/apply.conf"
destination=/opt/mcore-v097-storage
case "${1:---audit}" in
    --audit)
        [[ ! -e "$dropin" ]] || { echo "Remove $dropin to return to audit mode." >&2; exit 1; }
        ;;
    --apply)
        [[ -f "$unit" ]] && systemctl is-active --quiet mcore-v097-storage.service
        # Apply is a separate operator action after reviewing audit and verifying backups.
        install -d -m 755 "$unit.d"
        cat > "$dropin" <<EOF
[Service]
ExecStart=
ExecStart=$python $destination/storage.py --root $root --apply
ReadWritePaths=$root
EOF
        systemctl daemon-reload
        systemctl restart mcore-v097-storage.service
        exit
        ;;
    *) echo "Use --audit or --apply" >&2; exit 2 ;;
esac

install -d -m 755 "$destination"
install -m 644 "$paper/shared/storage.py" "$destination/storage.py"
cat > "$unit" <<EOF
[Unit]
Description=M-CORE v0.97 storage maintenance
After=mcore-v097-feed.service

[Service]
Type=simple
User=mcore
Group=mcore
ExecStart=$python $destination/storage.py --root $root
Nice=15
IOSchedulingClass=idle
NoNewPrivileges=yes
ProtectSystem=strict
PrivateTmp=yes
Environment=PYTHONDONTWRITEBYTECODE=1
StandardOutput=journal
StandardError=journal
SyslogLevelPrefix=yes
Restart=on-failure
RestartSec=30s

[Install]
WantedBy=multi-user.target
EOF
systemd-analyze verify "$unit"
systemctl daemon-reload
systemctl enable --now mcore-v097-storage.service
