#!/usr/bin/env bash
# Install the archive-aware startup code without restarting the live feed.
set -euo pipefail

[[ $(id -u) == 0 ]]
paper=$(cd -- "$(dirname -- "$0")" && pwd)
root=$(systemctl show mcore-v097-feed.service -p WorkingDirectory --value)
[[ "$root" =~ ^/home/mcore/[A-Za-z0-9._/-]+$ ]]
systemctl is-active --quiet mcore-v097-feed.service
destination=/opt/mcore-v097-journal-archive
producer="$root/src/paper/shared/producer.py"
backup=/var/backups/mcore-v097/pre-prune-v097/manifest.json
[[ -s "$backup" ]]
install -d -m 755 "$destination"
install -m 644 "$paper/shared/"{journal_archive,storage}.py "$destination/"
if ! cmp -s "$paper/shared/producer.py" "$producer"; then
    # Refuse to overwrite a locally modified producer.
    git -C "$root/src" -c safe.directory="$root/src" show HEAD:paper/shared/producer.py | cmp - "$producer"
    install -m 644 "$producer" "$destination/producer.original.py"
    staged=$(mktemp "$producer.XXXXXXXX")
    trap 'rm -f -- "$staged"' EXIT
    install -m 644 "$paper/shared/producer.py" "$staged"
    mv -T -- "$staged" "$producer"
fi

unit=/etc/systemd/system/mcore-v097-journal-archive
cat > "$unit.service" <<EOF
[Unit]
Description=M-CORE v0.97 lossless journal archiving
After=mcore-v097-feed.service
ConditionPathExists=$backup

[Service]
Type=oneshot
User=mcore
Group=mcore
ExecStart=/home/mcore/M-CORE/.venv/bin/python $destination/journal_archive.py --journal $root/market.sqlite3 --accounts $root/accounts --online --batches 16
TimeoutStartSec=90s
Nice=15
IOSchedulingClass=idle
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=$root
PrivateTmp=yes
Environment=PYTHONDONTWRITEBYTECODE=1
EOF
cat > "$unit.timer" <<'EOF'
[Unit]
Description=Schedule bounded journal archive passes

[Timer]
OnBootSec=45s
OnUnitInactiveSec=20s
AccuracySec=1s

[Install]
WantedBy=timers.target
EOF
systemd-analyze verify "$unit.service" "$unit.timer"
systemctl daemon-reload
systemctl start mcore-v097-journal-archive.service
