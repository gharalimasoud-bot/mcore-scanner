#!/usr/bin/env bash
set -euo pipefail

paper=$(cd -- "$(dirname -- "$0")" && pwd)
base=bcce7d32f26049761db7f296357f0ce00fac6b12
checkout=${1:?Pass the verified M-CORE source checkout}
[[ "$(git -C "$checkout" rev-parse "$base^{commit}")" == "$base" ]]
mkdir -p "$paper/runs"
temp=$(mktemp -d "$paper/runs/.D.XXXXXXXX")
trap 'rm -rf -- "$temp"' EXIT
git -C "$checkout" archive "$base" app requirements.txt scripts/init_v0965_paper.py | tar -xf - -C "$temp"
export GIT_CEILING_DIRECTORIES="$paper/runs"
(cd "$temp" && git apply --check "$paper/variant-d.patch" && git apply "$paper/variant-d.patch")
expected=$(git hash-object "$paper/B/app/strategy/ob_hybrid.py")
[[ "$expected" == "2db1a6b9b526bf3392fec3d6b8510383c6a2e31b" ]]
cp "$paper/B/app/strategy/ob_hybrid.py" "$temp/app/strategy/variant_b.py"
printf '%s\n' "$base" > "$temp/SOURCE_COMMIT"
mkdir "$paper/runs/D"
mv "$temp"/{app,scripts,requirements.txt,SOURCE_COMMIT} "$paper/runs/D/"
