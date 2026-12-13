#!/usr/bin/env bash
# Hot cutover for the existing e441982 paper service layout.
set -Eeuo pipefail

stage=$(realpath "${1:?Pass the server-verified swap staging directory}")
repo=$stage/repo
target=$(git -c safe.directory="$repo" -C "$repo" rev-parse HEAD)
base=e4419827bbf43c1e66b3ca5464b54af86201a3f2
root=$(systemctl show mcore-v097-feed -p WorkingDirectory --value)
feed_pid=$(systemctl show mcore-v097-feed -p MainPID --value)
live_code=/opt/mcore-v097-corrective-e4419827bbf4
python=/home/mcore/M-CORE/.venv/bin/python
backup=/var/backups/mcore-v097-swap-${target:0:12}/$(date -u +%Y%m%dT%H%M%SZ)
staged=$stage/accounts
dashboard=$root/src/paper/dashboard
profiles=(main lab-c)
views=(mcore-v097-main mcore-v097-comparison)

test "$feed_pid" -gt 1
test "$(cat "$live_code/COMMIT")" = "$base"
systemctl show mcore-v097-feed -p ExecStart --value | grep -F "$live_code/dispatch.py"
test "$(git -c safe.directory="$repo" -C "$repo" rev-parse HEAD^)" = "$base"
test "$(cat "$stage/verified")" = "$target"
test -f "$stage/checkpoint.bundle"

workers() {
    ps -o pid=,args= --ppid "$feed_pid" |
        awk -v file="$live_code/worker.py" -v profile="$1" '$3==file && $4==profile {print $1}'
}

install -d -m 700 "$backup" "$backup/shared" "$backup/dashboard/static"
cp -p "$stage/checkpoint.bundle" "$backup/"
cp -p "$live_code/"{COMMIT,dispatch.py,worker.py} "$backup/shared/"
for file in metrics.py reader.py static/dashboard.js; do
    cp -p "$dashboard/$file" "$backup/dashboard/$file"
done
for profile in "${profiles[@]}"; do
    account=$root/accounts/$profile
    install -m 644 /dev/null "$account/.paper-cutover.lock"
    install -d -m 700 "$backup/$profile/original"
done
a_before=$(workers lab-a)
b_before=$(workers lab-b)
test -n "$a_before" && test -n "$b_before"
exec 8<"$root/accounts/main/.paper-cutover.lock"
exec 9<"$root/accounts/lab-c/.paper-cutover.lock"
flock -x 8
flock -x 9

publish() {
    install -m 644 "$1" "$2.swap-next"
    mv -f "$2.swap-next" "$2"
}

kill_workers() {
    local profile pid
    for profile in "${profiles[@]}"; do
        pid=$(workers "$profile")
        if [[ -n "$pid" ]]; then
            [[ "$pid" =~ ^[0-9]+$ ]]
            if kill -TERM "$pid"; then
                for _ in {1..100}; do
                    [[ -d /proc/$pid ]] || break
                    sleep .05
                done
                test ! -d "/proc/$pid"
            fi
        fi
    done
}

rollback() {
    result=$?
    if ((result)); then
        trap - EXIT
        echo "Cutover failed. Restoring paper files from $backup" >&2
        systemctl stop "${views[@]}"
        flock -x 8
        flock -x 9
        kill_workers
        for profile in "${profiles[@]}"; do
            account=$root/accounts/$profile
            original=$backup/$profile/original
            for item in app data SOURCE_COMMIT; do
                if [[ -e "$original/$item" ]]; then
                    if [[ -e "$account/$item" ]]; then
                        mv "$account/$item" "$backup/$profile/failed-$item"
                    fi
                    mv "$original/$item" "$account/$item"
                elif [[ "$profile" == main && "$item" == SOURCE_COMMIT && -e "$account/$item" ]]; then
                    mv "$account/$item" "$backup/$profile/failed-$item"
                fi
            done
        done
        for file in COMMIT dispatch.py worker.py; do
            publish "$backup/shared/$file" "$live_code/$file"
        done
        for file in metrics.py reader.py static/dashboard.js; do
            publish "$backup/dashboard/$file" "$dashboard/$file"
        done
        flock -u 8
        flock -u 9
        systemctl start "${views[@]}"
    fi
}
trap rollback EXIT

# Keep the journal and Lab A/B workers running, including during backup.
primary=$(workers main)
comparison=$(workers lab-c)
[[ "$primary" =~ ^[0-9]+$ && "$comparison" =~ ^[0-9]+$ ]]
systemctl stop "${views[@]}"
publish "$repo/paper/shared/worker.py" "$live_code/worker.py"
kill_workers

"$python" "$repo/paper/shared/reset_swap_v097.py" "$root" "$staged" "$backup"
for profile in "${profiles[@]}"; do
    account=$root/accounts/$profile
    original=$backup/$profile/original
    for item in app data SOURCE_COMMIT; do
        if [[ -e "$account/$item" ]]; then
            mv "$account/$item" "$original/$item"
        fi
        if [[ -e "$staged/$profile/$item" ]]; then
            chown -R mcore:mcore "$staged/$profile/$item"
            mv "$staged/$profile/$item" "$account/$item"
        fi
    done
done
publish "$repo/paper/shared/dispatch.py" "$live_code/dispatch.py"
for file in metrics.py reader.py static/dashboard.js; do
    publish "$repo/paper/dashboard/$file" "$dashboard/$file"
done
printf '%s\n' "$target" > "$backup/COMMIT"
publish "$backup/COMMIT" "$live_code/COMMIT"

# Once delivery resumes, the dispatcher advances its in-memory high-water
# marks. A full history restore then needs a coordinated feed recovery.
trap - EXIT
flock -u 8
flock -u 9
systemctl start "${views[@]}"
"$python" "$repo/paper/shared/verify_swap_v097.py" "$root" "$backup"
test "$(systemctl show mcore-v097-feed -p MainPID --value)" = "$feed_pid"
test "$(workers lab-a)" = "$a_before"
test "$(workers lab-b)" = "$b_before"
test "$(workers main)" != "$primary"
test "$(workers lab-c)" != "$comparison"
echo "Deployed $target; restorable backup: $backup"
