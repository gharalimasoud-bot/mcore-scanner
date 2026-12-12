#!/usr/bin/env bash
set -euo pipefail

paper=$(cd -- "$(dirname -- "$0")" && pwd)
checkout=${1:?Pass the M-CORE source checkout}
scratch=${2:?Pass an empty verification directory}
python=${3:?Pass the Python executable with the M-CORE test dependencies}
scratch=$(cd "$scratch" && pwd)
export PYTHONDONTWRITEBYTECODE=1
"$paper/stage-v097.sh" "$checkout" "$scratch/accounts"
export MCORE_TEST_ACCOUNTS="$scratch/accounts"
for profile in main lab-a lab-b; do
    (cd "$scratch/accounts/$profile" &&
        MCORE_PAPER_PROFILE="$profile" "$python" -m pytest -q -p no:cacheprovider app/tests)
done
(cd "$scratch/accounts/lab-c" && "$python" -m pytest -q -p no:cacheprovider app/tests)
"$python" -m pytest -q -p no:cacheprovider "$paper/shared" "$paper/dashboard"
