#!/usr/bin/env bash
# Preserve the entire retired backup tree before removing its unpacked copy.
set -Eeuo pipefail
umask 077
cd /var/backups
archive=mcore-legacy-archive
install -d -m 700 "$archive"
exec 9>/run/lock/mcore-v0971-storage.lock
flock -n 9
for name in mcore-v097 mcore-v097-corrective-e4419827bbf4 mcore-v097-swap-efc93b957e66     mcore-v097-entry2-0e5e0e1575ab mcore-v097-entry-c58a10374fb0     mcore-v097-main-rollover-ceeef3ef6661 mcore-v097-main-latency-d0ef64a1f90e; do
    [[ -d "$name" && ! -L "$name" ]] || continue
    path="/var/backups/$name"
    # Fail closed if a process or mount references the directory.
    if findmnt -rn -o TARGET | awk -v p="$path" '$0==p||index($0,p"/")==1{f=1} END{exit !f}'; then
        echo "SKIP_MOUNT $path"; continue
    fi
    if (find /proc/[0-9]*/{fd,cwd,root,exe} -maxdepth 1 -type l -printf '%l\n' 2>/dev/null || true) |
        awk -v p="$path" '$0==p||index($0,p"/")==1{f=1} END{exit !f}'; then
        echo "SKIP_IN_USE $path"; continue
    fi
    target="$archive/$name.tar.zst"
    pending="$target.pending"
    if [[ ! -e "$target" ]]; then
        tar --one-file-system --numeric-owner --acls --xattrs -cf - -- "$name" |
            zstd -q -3 -T1 -f -o "$pending"
        zstd -tq "$pending"
        zstd -dc "$pending" | tar --numeric-owner --acls --xattrs -df -
        mv -T -- "$pending" "$target"
    else
        zstd -tq "$target"
        zstd -dc "$target" | tar --numeric-owner --acls --xattrs -df -
    fi
    # Compare every original file to the verified archive before removing the tree.
    sha256sum "$target" > "$target.sha256"
    sha256sum -c "$target.sha256"
    sync -f "$archive"
    echo "REMOVED_UNPACKED $path $(du -sB1 "$path" | cut -f1) ARCHIVE_BYTES $(stat -c %s "$target")"
    rm -rf --one-file-system -- "$path"
done
