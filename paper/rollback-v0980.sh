#!/usr/bin/env bash
set -euo pipefail
[[ $EUID -eq 0 ]] || exit 1
PRIOR=/etc/mcore-v0980.previous-units
[[ -f "$PRIOR" ]] || { echo "No recorded cutover state"; exit 1; }
systemctl disable --now mcore-v0980.service
while IFS=$'\t' read -r u a e; do
    [[ -n "$u" ]] || continue
    case "$u" in mcore-v0971.service|mcore-v0971-quotes.service) ;; *) echo "Unexpected unit"; exit 1;; esac
    if [[ "$e" == enabled ]]; then systemctl enable "$u"; fi
    if [[ "$a" == active ]]; then systemctl start "$u"; fi
done < "$PRIOR"
echo "Previous service state restored. v0.980 data retained. M-EDGE not restarted."
