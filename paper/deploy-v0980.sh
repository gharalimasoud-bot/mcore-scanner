#!/usr/bin/env bash
# Install only the pinned v0.980 paper release. No deletion, no OS upgrade.
set -Eeuo pipefail
umask 022
SHA="${1:?Usage: bash paper/deploy-v0980.sh EXACT_COMMIT_SHA RISK_MARGIN_FRACTION}"
RISK="${2:?Explicit risk fraction required, e.g. 0.15}"
ROOT="$(git rev-parse --show-toplevel)"
DEST=/opt/mcore-v0980
DATA=/var/lib/mcore-v0980
ENV=/etc/mcore-v0980.env
PRIOR=/etc/mcore-v0980.previous-units
UNIT=mcore-v0980.service
ARCHIVE=/var/lib/candle-archive
SWITCHED=0

[[ $EUID -eq 0 ]] || { echo "Run inside root server terminal"; exit 1; }
[[ "$SHA" =~ ^[0-9a-f]{40}$ && "$(git -C "$ROOT" rev-parse HEAD)" == "$SHA" ]] || { echo "Commit mismatch"; exit 1; }
[[ -z "$(git -C "$ROOT" status --porcelain --untracked-files=no)" ]] || { echo "Tracked files changed"; exit 1; }
for cmd in git tar python3 curl systemctl df; do command -v "$cmd" >/dev/null; done
id mcore >/dev/null
python3 - "$RISK" <<'PY'
import sys,math
v=float(sys.argv[1])
assert math.isfinite(v) and 0<v<=.25,"Risk must be >0 and <=0.25 of margin"
PY

echo "=== DISK / INODES / RAM ==="
df -hT / /opt /var/lib
df -i / /opt /var/lib
free -h
for d in /opt /var/lib; do
    free_bytes="$(df -PB1 "$d" | awk 'NR==2 {print $4}')"
    (( free_bytes >= 5368709120 )) || { echo "Need at least 5 GiB free on $d"; exit 1; }
done
for d in "$DEST" "$DATA" "$ENV" "$PRIOR" "/etc/systemd/system/$UNIT"; do
    [[ ! -e "$d" ]] || { echo "Existing v0.980 deployment artifact: $d; stop for inspection"; exit 1; }
done
[[ -d "$ARCHIVE/m-edge-kline-shadow" && -f "$ARCHIVE/mcore-candles.db" ]] || {
    echo "Preserved candle archive missing"; exit 1; }
python3 - "$ARCHIVE/mcore-candles.db" <<'PY'
import sqlite3,sys
with sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True) as db:
    assert db.execute("PRAGMA quick_check").fetchone()[0]=="ok"
    print("Candle archive verified read-only")
PY
if systemctl list-units --type=service --state=running --no-legend | grep -Ei 'm-edge|medge'; then
    echo "M-EDGE still running; no cutover"; exit 1
fi
if systemctl list-units --type=timer --state=active --no-legend | grep -Ei 'm-edge|medge'; then
    echo "M-EDGE timer still active; no cutover"; exit 1
fi

echo "=== RECOVER SAVED MARKET UNIVERSE ==="
MARKETS_JSON="$(python3 - "$ARCHIVE" <<'PY'
import json,sys,pathlib,re
root=pathlib.Path(sys.argv[1])
pattern=re.compile(r"[A-Z0-9]+-SWAP-USDT")
def symbols(name):
    return {p.stem for p in (root/name).glob("*.json") if pattern.fullmatch(p.stem)}
shadow=symbols("m-edge-kline-shadow")
seed=symbols("independent-seed")
combined=shadow|seed
print(f"Shadow={len(shadow)}, seed={len(seed)}, union={len(combined)}",file=sys.stderr)
if len(combined)!=50 or "BTC-SWAP-USDT" not in combined:
    print("Seed-only:",sorted(seed-shadow),file=sys.stderr)
    print("Shadow-only:",sorted(shadow-seed),file=sys.stderr)
    raise SystemExit("Cannot recover exactly 50 saved markets; no substitution made")
print(json.dumps(sorted(combined),indent=2))
PY
)"
echo "=== STAGE PINNED SOURCE ==="
install -d -m 0755 "$DEST"
install -d -m 0750 -o mcore -g mcore "$DATA"
git -C "$ROOT" archive "$SHA" paper/v0971 | tar -xf - --strip-components=2 -C "$DEST"
printf '%s\n' "$SHA" > "$DEST/RELEASE_SHA"
printf '%s\n' "$MARKETS_JSON" > "$DATA/markets.json"
chown mcore:mcore "$DATA/markets.json"
chmod 0640 "$DATA/markets.json"
python3 -m venv "$DEST/.venv"
"$DEST/.venv/bin/python" -m pip install --disable-pip-version-check -r "$DEST/requirements-v0980.txt" pytest
"$DEST/.venv/bin/python" -m pip check
echo "=== TEST BEFORE SWITCHING SERVICES ==="
(
  cd "$DEST"
  export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1
  "$DEST/.venv/bin/python" -m compileall -q app
  "$DEST/.venv/bin/python" -m pytest -q tests
)
if command -v nginx >/dev/null; then nginx -t; fi

# Do not stop unknown M-CORE services. Only the exact previously deployed units.
unknown="$(systemctl list-units --type=service --state=running --no-legend |
  awk '{print $1}' | grep -Ei '^mcore' | grep -Ev '^mcore-v0971(-quotes)?\.service$' || true)"
[[ -z "$unknown" ]] || { echo "Unexpected active M-CORE service(s): $unknown"; exit 1; }
install -m 0644 "$DEST/mcore-v0980.service" "/etc/systemd/system/$UNIT"
install -m 0700 /dev/null "$PRIOR"
for u in mcore-v0971.service mcore-v0971-quotes.service; do
    load="$(systemctl show "$u" --property=LoadState --value 2>/dev/null || true)"
    [[ "$load" == loaded ]] || continue
    a="$(systemctl is-active "$u" 2>/dev/null || true)"
    e="$(systemctl is-enabled "$u" 2>/dev/null || true)"
    printf '%s\t%s\t%s\n' "$u" "$a" "$e" >> "$PRIOR"
done
write_env() {
    local admission="$1"
    cat > "$ENV" <<EOF
MCORE0980_DATA=$DATA
MCORE0980_MARKETS=$DATA/markets.json
MCORE0980_RISK=$RISK
MCORE0980_ADMISSION=$admission
EOF
    chmod 0644 "$ENV"
}
rollback() {
    local rc="${1:-1}"
    trap - ERR INT TERM
    set +e
    if (( SWITCHED )); then
        echo "=== CUTOVER FAILED: ROLLING BACK ==="
        systemctl disable --now "$UNIT"
        while IFS=$'\t' read -r u a e; do
            [[ -n "$u" ]] || continue
            [[ "$e" == enabled ]] && systemctl enable "$u"
            [[ "$a" == active ]] && systemctl start "$u"
        done < "$PRIOR"
        journalctl -u "$UNIT" -n 40 --no-pager
    fi
    echo "No old database or candle archive has been deleted."
    exit "$rc"
}
trap 'rollback $?' ERR
trap 'rollback 130' INT TERM
write_env 0
systemctl daemon-reload
SWITCHED=1
while IFS=$'\t' read -r u a e; do
    [[ -n "$u" ]] || continue
    systemctl stop "$u"
    if [[ "$e" == enabled ]]; then systemctl disable "$u"; fi
done < "$PRIOR"

wait_ready() {
    local admission="$1"
    for ((attempt=0;attempt<60;attempt++)); do
        if status="$(curl --noproxy '*' -fsS --max-time 3 http://127.0.0.1:8000/api/engine/status 2>/dev/null)" &&
           python3 - "$status" "$admission" <<'PY'
import json,sys
s=json.loads(sys.argv[1])
assert s["version"]=="0.980" and s["paper_only"] is True and s["real_orders"] is False
assert s["entry_enabled"] is (sys.argv[2]=="1")
assert s["running"] and s["validated"] and s["clock_ok"] and s["connected"]
assert s["markets"]==50 and s["ready"]>=45 and s["fresh_books"]>=45 and not s["error"]
print(json.dumps(s,indent=2))
PY
        then return 0; fi
        sleep 5
    done
    echo "Live readiness gate failed"; return 1
}

echo "=== LIVE READINESS (ADMISSION OFF) ==="
systemctl start "$UNIT"
wait_ready 0

echo "=== ENABLE PAPER ADMISSION ==="
write_env 1
systemctl restart "$UNIT"
wait_ready 1
systemctl enable "$UNIT"
SWITCHED=0
trap - ERR INT TERM
echo "=== RELEASE INSTALLED ==="
cat "$DEST/RELEASE_SHA"
curl --noproxy '*' -fsS http://127.0.0.1:8000/api/health
echo
df -h /
echo "M-EDGE remains stopped; old M-CORE files and archived candles untouched."
