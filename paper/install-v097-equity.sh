#!/usr/bin/env bash
# Install the low-priority reporting timer for a staged v0.97 Main account.
set -euo pipefail

[[ $(id -u) == 0 ]]
account=${1:?Pass the deployed Main account directory}
python=${2:?Pass the paper Python executable}
[[ "$account" =~ ^/home/mcore/[A-Za-z0-9._/-]+$ ]]
[[ "$python" =~ ^/home/mcore/[A-Za-z0-9._/-]+$ ]]
[[ -f "$account/app/web/equity_history.py" && -x "$python" ]]
service=/etc/systemd/system/mcore-v097-equity.service
timer=/etc/systemd/system/mcore-v097-equity.timer

cat > "$service" <<EOF
[Unit]
Description=M-CORE v0.97 Main hourly paper equity
After=mcore-v097-feed.service
StartLimitIntervalSec=120
StartLimitBurst=4

[Service]
Type=oneshot
User=mcore
Group=mcore
Nice=15
IOSchedulingClass=best-effort
IOSchedulingPriority=6
WorkingDirectory=$account
ExecStart=$python -m app.web.equity_history
Environment=PYTHONDONTWRITEBYTECODE=1
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=$account/data
UMask=0077
Restart=on-failure
RestartSec=10s
EOF
cat > "$timer" <<'EOF'
[Unit]
Description=Record Main paper equity each UTC hour

[Timer]
OnCalendar=*-*-* *:00:00 UTC
AccuracySec=1s
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemd-analyze verify "$service" "$timer"
systemctl daemon-reload
systemctl enable --now mcore-v097-equity.timer
