#!/usr/bin/env bash
set -Eeuo pipefail
cd "$(dirname "$0")"
[[ $(id -u) == 0 ]]
systemctl is-active --quiet mcore-v0971 mcore-v0971-quotes
# The v0.97 jobs point to the retired database. Refuse to schedule duplicates.
for unit in mcore-backup.timer mcore-v097-backup.timer mcore-v097-storage.service     mcore-v097-disk-growth.timer mcore-v097-journal-archive.timer; do
    if systemctl is-active --quiet "$unit"; then
        echo "Conflicting legacy job $unit is active" >&2
        exit 1
    fi
done
install -d -m 755 /opt/mcore-v0971-maintenance /etc/systemd/journald.conf.d
install -d -m 700 /var/backups/mcore-v0971-managed/{rotating,rollback} /var/lib/mcore-v0971-storage
install -m 644 storage.py /opt/mcore-v0971-maintenance/storage.py
install -m 644 journald.conf /etc/systemd/journald.conf.d/60-mcore-retention.conf
install -m 644 mcore-v0971-storage@.service mcore-v0971-storage-*.timer /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/mcore-v0971-storage@.service /etc/systemd/system/mcore-v0971-storage-*.timer
systemctl daemon-reload
systemctl enable --now mcore-v0971-storage-{backup,monitor,daily}.timer
