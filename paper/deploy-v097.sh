#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

die() { printf '%s\n' "$*" >&2; exit 1; }
[[ $EUID == 0 && $(uname -s) == Linux ]] || die 'Run on the M-CORE Linux server as root.'
release=${1:?Pass the verified v0.97 commit}
[[ "$release" =~ ^[0-9a-f]{40}$ ]] || die 'Expected a full commit SHA.'
legacy_feed=mcore-paper-bcd.service
legacy_ui=mcore.service
legacy_comparison=mcore-paper-dashboard.service
old_units=("$legacy_comparison" "$legacy_feed" "$legacy_ui")
new_units=(mcore-v097-feed.service mcore-v097-main.service mcore-v097-comparison.service)
legacy_app=/home/mcore/M-CORE
python="$legacy_app/.venv/bin/python"
base=bcce7d32f26049761db7f296357f0ce00fac6b12
scanner_base=735c261085ac66038215e588a98ca8d1c767aaae
scanner_url=https://github.com/gharalimasoud-bot/mcore-scanner.git
core_url=https://github.com/gharalimasoud-bot/mcore.git

exec 9>/run/lock/mcore-deploy.lock
flock -n 9 || die 'Another M-CORE deployment is running.'
exec 8>/run/lock/mcore-dashboard-deploy.lock
flock -n 8 || die 'Another dashboard deployment is running.'

run_as_mcore() { sudo -n -H -u mcore -- "$@"; }
gitm() { run_as_mcore git "$@"; }
legacy=$(systemctl show "$legacy_feed" --property=WorkingDirectory --value)
[[ "$legacy" =~ ^/home/mcore/paper-bcd-canary-[[:alnum:]]+$ && $(realpath "$legacy") == "$legacy" ]]
[[ $(realpath "$legacy_app") == "$legacy_app" ]]
[[ $(systemctl show "$legacy_ui" --property=WorkingDirectory --value) == "$legacy_app" ]]
root="$legacy/v097-${release:0:12}"
account_root="$root/accounts"
[[ ! -e "$root" && ! -L "$root" ]] || die "Release directory already exists: $root"

systemctl is-active --quiet nginx
nginx -t
public_ip=${MCORE_PUBLIC_IP:-65.109.213.125}
[[ "$public_ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
public() { curl --connect-to "$public_ip:443:127.0.0.1:443" -fsS --max-time 8 "https://$public_ip$1"; }
public /comparison/api/state > /dev/null
public_main=0
if public / > /dev/null 2>&1; then public_main=1; fi
previously_active=()
for unit in "${old_units[@]}"; do
    [[ $(systemctl show "$unit" --property=LoadState --value) == loaded ]] ||
        die "Legacy unit is not loaded: $unit"
    state=$(systemctl show "$unit" --property=ActiveState --value)
    case "$unit:$state" in
        *:active) previously_active+=("$unit") ;;
        "$legacy_feed:failed"|"$legacy_feed:inactive")
            printf 'Legacy feed is %s; rollback will leave it stopped.\n' "$state" >&2 ;;
        *) die "Unexpected legacy unit state: $unit ($state)" ;;
    esac
done
for unit in "${new_units[@]}"; do
    [[ $(systemctl show "$unit" --property=LoadState --value) == not-found ]]
    [[ ! -e "/etc/systemd/system/$unit" && ! -L "/etc/systemd/system/$unit" ]]
done
[[ $(gitm -C "$legacy/src" remote get-url origin) == "$scanner_url" ]]
case "$(gitm -C "$legacy_app" remote get-url origin)" in
    "$core_url"|git@github.com:gharalimasoud-bot/mcore.git) ;;
    *) die 'Unexpected M-CORE source remote.' ;;
esac
[[ $(gitm -C "$legacy_app" rev-parse HEAD) == "$base" ]]
[[ -x "$python" ]]
curl -fsS --max-time 5 http://127.0.0.1:8000/api/health |
    "$python" -c 'import json,sys; assert json.load(sys.stdin)["strategy_revision"] == "v0965"'
curl -fsS --max-time 5 http://127.0.0.1:8013/comparison/api/state |
    "$python" -c 'import json,sys; assert set(json.load(sys.stdin)["variants"]) == {"B","C","D"}'
gitm -C "$legacy/src" fetch origin refs/heads/paper/v097
[[ $(gitm -C "$legacy/src" rev-parse FETCH_HEAD) == "$release" ]] || die 'GitHub branch moved.'
gitm -C "$legacy/src" merge-base --is-ancestor "$scanner_base" "$release"

check_space() {
    local minimum=$1 path=$2 available
    available=$(df -PB1 -- "$path" | awk 'NR == 2 {print $4}')
    [[ "$available" =~ ^[0-9]+$ ]] && (( available >= minimum )) ||
        die "Insufficient free space at $path: ${available:-unknown} bytes available, $minimum required."
}
check_space 536870912 "$legacy"

# All test and live databases are built under new paths before the cutover.
run_as_mcore mkdir -m 700 -- "$root" "$root/verify"
gitm clone --branch paper/v097 --single-branch "$scanner_url" "$root/src"
[[ $(gitm -C "$root/src" rev-parse HEAD) == "$release" ]] || die 'GitHub branch moved during staging.'
gitm -C "$root/src" checkout --detach "$release"
paper="$root/src/paper"
(
    cd -- "$root/verify"
    run_as_mcore bash "$paper/verify-v097.sh" "$legacy_app" "$root/verify" "$python"
)
run_as_mcore rm -rf -- "$root/verify"
run_as_mcore bash "$paper/stage-v097.sh" "$legacy_app" "$account_root"
(
    cd "$account_root/main"
    run_as_mcore env PYTHONDONTWRITEBYTECODE=1 "$python" -m scripts.init_v0965_paper data/paper-b.sqlite3
)
# Start the worker protocol with an empty capture to initialize four schemas
# and verify the journal has no observations before starting the live stream.
run_as_mcore touch "$root/empty.jsonl"
run_as_mcore env PYTHONDONTWRITEBYTECODE=1 "$python" "$paper/shared/dispatch.py" \
    --accounts "$account_root" --journal "$root/market.sqlite3" --capture "$root/empty.jsonl"
run_as_mcore "$python" - "$account_root" "$root/market.sqlite3" <<'PY'
from pathlib import Path
import sqlite3
import sys

accounts = Path(sys.argv[1])
databases = [root / "data" / ("mcore-v0962.db" if root.name == "lab-c" else "paper-b.sqlite3")
             for root in sorted(accounts.iterdir())]
assert len(databases) == 4 and len({path.stat().st_ino for path in databases}) == 4
for path in databases:
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT value FROM trading_meta WHERE key='initial_equity'").fetchone() == ("1000",)
        for table in ("v093_trades", "ob_setups", "v093_trade_events", "v093_setup_events", "candles"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
with sqlite3.connect(Path(sys.argv[2]).as_uri() + "?mode=ro", uri=True) as db:
    assert db.execute("SELECT COUNT(*) FROM observations").fetchone() == (0,)
PY

# Each existing database and its SQLite journal family must match the known deployment.
db_paths=(
    "$legacy_app/data/mcore-v0962.db"
    "$legacy/src/paper/B/data/paper-b.sqlite3"
    "$legacy/src/paper/runs/C/data/mcore-v0962.db"
    "$legacy/src/paper/runs/D/data/mcore-v0962.db"
    "$legacy/src/paper/B/data/feed-progress.sqlite3"
    "$legacy/src/paper/runs/C/data/feed-progress.sqlite3"
    "$legacy/src/paper/runs/D/data/feed-progress.sqlite3"
    "$legacy/market.sqlite3"
)
for path in "${db_paths[@]}"; do
    [[ -f "$path" && ! -L "$path" && $(realpath "$path") == "$path" ]]
done

backup_parent=/var/backups/mcore
install -d -m 700 "$backup_parent"
backup=$(mktemp -d "$backup_parent/v097-reset.XXXXXXXX")
units=$(mktemp -d /run/mcore-v097.XXXXXXXX)
created=()
quarantined=()
previously_enabled=()
for unit in "${old_units[@]}"; do
    if [[ $(systemctl is-enabled "$unit" 2>/dev/null || true) == enabled ]]; then
        previously_enabled+=("$unit")
    fi
done
stopped=0
complete=0
cleanup() {
    rc=$?
    trap - EXIT
    if (( ! complete )); then
        set +e
        if (( stopped )); then
            systemctl stop "${new_units[@]}"
            for path in "${quarantined[@]}"; do
                mv -- "$backup$path" "$path" || printf 'Restore failed: %s\n' "$path" >&2
            done
        fi
        if (( ${#created[@]} )); then
            systemctl disable "${created[@]}"
            for unit in "${created[@]}"; do rm -f -- "/etc/systemd/system/$unit"; done
            systemctl daemon-reload
        fi
        if (( stopped )); then
            if (( ${#previously_enabled[@]} )); then systemctl enable "${previously_enabled[@]}"; fi
            if (( ${#previously_active[@]} )); then
                systemctl start "${previously_active[@]}" || echo 'Legacy service restart failed.' >&2
            fi
        fi
        echo "Cutover failed. Release and rollback files retained at $root and $backup." >&2
    fi
    rm -rf -- "$units"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

write_unit() {
    local unit=$1 description=$2 directory=$3 command=$4
    shift 4
    {
        printf '[Unit]\nDescription=%s\nAfter=network-online.target\nWants=network-online.target\n' "$description"
        printf '\n[Service]\nType=simple\nUser=mcore\nGroup=mcore\n'
        printf 'WorkingDirectory=%s\nExecStart=%s\nEnvironment=PYTHONDONTWRITEBYTECODE=1\n' "$directory" "$command"
        printf 'NoNewPrivileges=true\nPrivateTmp=true\nProtectSystem=strict\nReadOnlyPaths=%s %s\nUMask=0077\n' "$legacy_app" "$paper"
        if (( $# )); then printf '%s\n' "$@"; fi
        printf '\n[Install]\nWantedBy=multi-user.target\n'
    } > "$units/$unit"
}
write_unit "${new_units[0]}" 'M-CORE v0.97 four paper engines' "$root" \
    "$python $paper/shared/dispatch.py --accounts $account_root --journal $root/market.sqlite3 --live" \
    "ReadWritePaths=$root" 'KillMode=mixed' 'TimeoutStopSec=200' 'Restart=on-failure' 'RestartSec=10'
write_unit "${new_units[1]}" 'M-CORE v0.97 Main paper dashboard' "$account_root/main" \
    "$python -m uvicorn app.main:app --host 127.0.0.1 --port 8000" \
    "ReadWritePaths=$account_root/main/data" 'Environment=MCORE_PAPER_SHARED_FEED=1' \
    "Environment=MCORE_PAPER_JOURNAL=$root/market.sqlite3" 'Restart=on-failure'
write_unit "${new_units[2]}" 'M-CORE v0.97 Lab comparison' "$root" \
    "$python $paper/dashboard/server.py --root $root --port 8013" \
    'Restart=on-failure'
systemd-analyze verify "$units/"*.service
for unit in "${new_units[@]}"; do
    install -m 644 "$units/$unit" "/etc/systemd/system/$unit"
    created+=("$unit")
done
systemctl daemon-reload

check_space 268435456 "$legacy"
stopped=1
systemctl stop "${old_units[@]}"
for unit in "${old_units[@]}"; do
    state=$(systemctl show "$unit" --property=ActiveState --value)
    [[ "$state" == inactive || "$state" == failed ]] || die "Legacy unit did not stop: $unit ($state)"
done
systemctl start "${new_units[@]}"
healthy=0
for ((attempt=0; attempt<60; attempt++)); do
    if curl -fsS --max-time 4 http://127.0.0.1:8000/ -o "$backup/main.html" &&
       grep -q 'data-page="lab"' "$backup/main.html" &&
       curl -fsS --max-time 4 http://127.0.0.1:8000/api/v093/overview -o "$backup/main.json" &&
       curl -fsS --max-time 4 http://127.0.0.1:8000/chart -o /dev/null &&
       curl -fsS --max-time 4 http://127.0.0.1:8013/comparison/api/state -o "$backup/comparison.json" &&
       "$python" - "$backup" "$root/market.sqlite3" <<'PY'
import json
from pathlib import Path
import sqlite3
import sys

backup = Path(sys.argv[1])
main = json.loads((backup / "main.json").read_text())
comparison = json.loads((backup / "comparison.json").read_text())
assert main["strategy_revision"] == "v0.97" and main["initial_equity_usd"] == 1000
assert set(comparison["variants"]) == {"main", "lab-a", "lab-b", "lab-c"}
assert all(v["metrics"]["initial"] == 1000 for v in comparison["variants"].values())
assert comparison["feed"]["status"] == "Live" and comparison["feed"]["sync"] == "Synchronized"
with sqlite3.connect(Path(sys.argv[2]).as_uri() + "?mode=ro", uri=True) as db:
    kinds = {row[0] for row in db.execute(
        "SELECT DISTINCT json_extract(payload,'$.kind') FROM observations WHERE acknowledged=1")}
assert {"contracts", "candles", "clock", "tick"} <= kinds
PY
    then healthy=1; break; fi
    sleep 3
done
(( healthy )) || die 'The four-worker live cutover did not pass health checks.'
public /comparison/api/state > "$backup/public-comparison.json"
"$python" - "$backup/public-comparison.json" <<'PY'
import json
import sys

with open(sys.argv[1]) as response:
    state = json.load(response)
assert set(state["variants"]) == {"main", "lab-a", "lab-b", "lab-c"}
assert all(variant["metrics"]["initial"] == 1000 for variant in state["variants"].values())
PY
public /comparison/ > "$backup/public-comparison.html"
grep -q 'data-choice="lab-c"' "$backup/public-comparison.html"
if (( public_main )); then
    public / > "$backup/public-main.html"
    grep -q 'data-page="lab"' "$backup/public-main.html"
fi
for unit in "${new_units[@]}"; do systemctl is-active --quiet "$unit"; done
for unit in "${old_units[@]}"; do
    if systemctl is-active --quiet "$unit"; then die "Legacy service still active: $unit"; fi
done
systemctl enable "${new_units[@]}"
if (( ${#previously_enabled[@]} )); then systemctl disable "${previously_enabled[@]}"; fi

# Verified replacement is running. Remove old runtime state from operational
# paths while keeping root-only recovery copies and leaving Git trees in place.
# A rename on the same filesystem preserves the rollback data without copying it.
for path in "${db_paths[@]}" "$legacy/market.lock"; do
    [[ $(stat -c %d -- "$(dirname "$path")") == "$(stat -c %d -- "$backup")" ]] ||
        die "Rollback archive is on a different filesystem: $path"
done
for database in "${db_paths[@]}" "$legacy/market.lock"; do
    for suffix in '' -wal -shm -journal; do
        path="$database$suffix"
        [[ ! -L "$path" ]] || die "Unexpected symlink: $path"
        if [[ -e "$path" ]]; then
            [[ -f "$path" && $(realpath "$path") == "$path" ]]
            if command -v lsof >/dev/null && lsof -t -- "$path" >/dev/null 2>&1; then
                die "Legacy runtime file is still open: $path"
            fi
            mkdir -p -- "$(dirname "$backup$path")"
            mv -- "$path" "$backup$path"
            quarantined+=("$path")
        fi
    done
done
complete=1
printf 'M-CORE v0.97 running at %s\nAccount databases: %s\nArchived legacy state: %s\n' "$release" "$account_root" "$backup"
if [[ ${MCORE_PURGE_LEGACY_STATE:-0} == 1 ]]; then
    for path in "${quarantined[@]}"; do
        rm -- "$backup$path"
    done
    printf 'Deleted %s archived legacy runtime files after health checks.\n' "${#quarantined[@]}"
fi
