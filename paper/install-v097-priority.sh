#!/usr/bin/env bash
# Apply Main-first CPU and I/O scheduling without a feed restart.
set -euo pipefail

[[ $(id -u) == 0 ]]
paper=$(cd -- "$(dirname -- "$0")" && pwd)
service=mcore-v097-feed.service
root=$(systemctl show "$service" -p WorkingDirectory --value)
[[ "$root" =~ ^/home/mcore/[A-Za-z0-9._/-]+$ ]]
parent=$(systemctl show "$service" -p MainPID --value)
[[ "$parent" =~ ^[1-9][0-9]+$ ]]
worker="$root/src/paper/shared/worker.py"
declare -A live
while read -r pid; do
    mapfile -d '' -t argv < "/proc/$pid/cmdline"
    if [[ ${argv[1]:-} == "$worker" && ${argv[3]:-} == "$root/accounts/${argv[2]:-}" ]]; then
        live[${argv[2]}]=$pid
    fi
done < <(pgrep -P "$parent")
for profile in main lab-a lab-b lab-c; do [[ -n ${live[$profile]:-} ]]; done
if ! cmp -s "$paper/shared/worker.py" "$worker"; then
    git -C "$root/src" -c safe.directory="$root/src" show HEAD:paper/shared/worker.py | cmp - "$worker"
    staged=$(mktemp "$worker.XXXXXXXX")
    trap 'rm -f -- "$staged"' EXIT
    install -m 644 "$paper/shared/worker.py" "$staged"
    mv -T -- "$staged" "$worker"
fi
dropin=/etc/systemd/system/$service.d
install -d -m 755 "$dropin"
cat > "$dropin/main-priority.conf" <<'EOF'
[Service]
Nice=-5
IOSchedulingClass=best-effort
IOSchedulingPriority=2
Environment=MCORE_PRIORITIZE_MAIN=1
EOF
systemctl daemon-reload
[[ "$parent" == "$(systemctl show "$service" -p MainPID --value)" ]]
renice -n -5 -p "$parent" "${live[main]}"
ionice -c 2 -n 2 -p "$parent" -p "${live[main]}"
for profile in lab-a lab-b lab-c; do
    renice -n 0 -p "${live[$profile]}"
    ionice -c 2 -n 5 -p "${live[$profile]}"
done
