#!/usr/bin/env bash
set -euo pipefail

paper=$(cd -- "$(dirname -- "$0")" && pwd)
scanner=$(dirname "$paper")
base=bcce7d32f26049761db7f296357f0ce00fac6b12
old_b=735c261085ac66038215e588a98ca8d1c767aaae
checkout=${1:?Pass the M-CORE source checkout}
destination=${2:?Pass a new accounts directory}
[[ ! -e "$destination" && ! -L "$destination" ]]
[[ "$(git -C "$checkout" rev-parse "$base^{commit}")" == "$base" ]]
temp=$(mktemp -d "$(dirname "$destination")/.v097-accounts.XXXXXXXX")
trap 'if [[ -d "$temp" ]]; then rm -rf -- "$temp"; fi' EXIT
for profile in main lab-a lab-b; do
    mkdir "$temp/$profile"
    cp -R "$paper/B/app" "$temp/$profile/"
    cp "$paper/B/requirements.txt" "$temp/$profile/"
done
lab="$temp/lab-c"
mkdir "$lab"
git -C "$checkout" archive "$base" app requirements.txt scripts/init_v0965_paper.py | tar -xf - -C "$lab"
(cd "$lab" && GIT_CEILING_DIRECTORIES="$temp" git apply "$paper/lab-c-cyclic-exits.patch" "$paper/v097-lab-c.patch" "$paper/v097-entry-lab-c.patch" "$paper/v097-feed-lab-c.patch" && GIT_CEILING_DIRECTORIES="$temp" git apply "$paper/v097-corrective-lab-c.patch")
git -C "$scanner" show "$old_b:paper/B/app/strategy/ob_hybrid.py" > "$lab/app/strategy/variant_b.py"
cp "$paper/B/app/trading/"{paper_risk,corrective_v097}.py "$lab/app/trading/"
printf '%s\n' "$base" > "$lab/SOURCE_COMMIT"
main="$temp/main"
cp "$lab"/app/web/{index.html,chart.py,chart.html,chart.js} "$main/app/web/"
cp -R "$lab/app/web/vendor" "$main/app/web/"
(cd "$main" && GIT_CEILING_DIRECTORIES="$temp" git apply "$paper/v097-main-ui.patch" "$paper/v097-equity-ui.patch" && GIT_CEILING_DIRECTORIES="$temp" git apply "$paper/v097-corrective-main-ui.patch")
# Keep the routing directories and DB filenames tied to the paper accounts.
cp -R "$main/app/web" "$temp/main-web"
mv "$main/app" "$temp/variant-b"
mv "$lab/app" "$main/app"
mv "$lab/scripts" "$lab/SOURCE_COMMIT" "$main/"
cp "$lab/requirements.txt" "$main/requirements.txt"
cp "$paper/B/app/trading/paper_profile.py" "$main/app/trading/"
cp "$temp/main-web/"{index.html,feed_view.py} "$main/app/web/"
rm -r "$temp/main-web"
mv "$temp/variant-b" "$lab/app"
cp "$paper/B/requirements.txt" "$lab/requirements.txt"
sed 's/"paper-b.sqlite3"/"mcore-v0962.db"/' "$lab/app/core/database.py" > "$lab/database.py"
mv "$lab/database.py" "$lab/app/core/database.py"
(cd "$main" && GIT_CEILING_DIRECTORIES="$temp" git apply "$paper/v097-swap-main.patch")
(cd "$main" && GIT_CEILING_DIRECTORIES="$temp" git apply "$paper/v097-main-latency.patch")
(cd "$main" && GIT_CEILING_DIRECTORIES="$temp" git apply "$paper/v097-main-rollover.patch")
mv "$temp" "$destination"
