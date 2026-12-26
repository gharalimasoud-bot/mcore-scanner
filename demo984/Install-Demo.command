#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
dest=root@65.109.213.125
opts=(-o BatchMode=yes -o StrictHostKeyChecking=yes -o ForwardAgent=no -o ConnectTimeout=10)
echo "Checking Paper, Shadow lock and dashboard version. No API credentials required."
ssh "${opts[@]}" "$dest" 'systemctl is-active --quiet mcore-v0980-native && test -f /etc/mcore-live983/KILL && test ! -e /opt/mcore-sim984 && echo "a0fbb922b2a02a85cff7b2f784844fcd8f50d9c63ae97c955f1193d8aee4cce1  /opt/mcore-v0980-native/app/web/index.html" | sha256sum -c -'
git diff --quiet HEAD -- demo984 paper/v0971/app live983/sizing.py
git archive HEAD demo984 paper/v0971/app live983/sizing.py | ssh "${opts[@]}" "$dest" 'set -eu; stage=$(mktemp -d /var/tmp/mcore984.XXXXXXXX); cd "$stage"; tar -xf -; bash demo984/install.sh'
