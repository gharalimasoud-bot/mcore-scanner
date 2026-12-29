set -eu
cd /opt/mcore-tp-shadow
for mode in paper demo; do
 app=/opt/mcore-v0980-native
 user=mcore
 if [ "$mode" = demo ]; then app=/opt/mcore-sim984; user=mcore-sim984; fi
 sed -e "s|@USER@|$user|g;s|@APP@|$app|g;s|@MODE@|$mode|g" shadow.service > /etc/systemd/system/mcore-tp-$mode.service
done
systemctl daemon-reload
systemctl enable --now mcore-tp-{paper,demo}
