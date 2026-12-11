#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ! "$2" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Usage: $0 DEPLOYED_SOURCE_CHECKOUT VERIFIED_DEPLOYED_COMMIT" >&2
    exit 2
fi

paper_dir=$(cd -- "$(dirname -- "$0")" && pwd)
source_checkout=$1
deployed_commit=$2
[[ "$(git -C "$source_checkout" rev-parse HEAD)" == "$deployed_commit" ]]
[[ -z "$(git -C "$source_checkout" status --porcelain --untracked-files=no)" ]]
git -C "$source_checkout" cat-file -e "$deployed_commit:app/trading/v0962_accounting.py"

mkdir -p "$paper_dir/runs"
staging=$(mktemp -d "$paper_dir/runs/.C.XXXXXXXX")
trap 'rm -rf -- "$staging"' EXIT
git -C "$source_checkout" archive "$deployed_commit" app requirements.txt scripts/init_v0965_paper.py | tar -xf - -C "$staging"
printf '%s\n' "$deployed_commit" > "$staging/SOURCE_COMMIT"
# Create the destination atomically. Refuse to overwrite any existing run.
mkdir -- "$paper_dir/runs/C"
mv -- "$staging"/app "$staging"/scripts "$staging"/requirements.txt "$staging"/SOURCE_COMMIT "$paper_dir/runs/C/"
printf 'Staged C at %s\n' "$paper_dir/runs/C"
