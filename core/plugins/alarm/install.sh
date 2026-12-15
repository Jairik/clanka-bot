#!/bin/sh
# Install or update the alarm plugin for bare Hermes on the Pi. Run as rbpi from the repo:
#
#   sh core/plugins/alarm/install.sh            # copy plugin, (re)start hermes-alarm
#   sh core/plugins/alarm/install.sh --first    # also: unit, sandbox drop-in, enable plugin, tailscale serve
#
# Safe to re-run. Alarms and sounds live in /home/hermes/.hermes/plugin-data/alarm and are never touched.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../../.." && pwd)
DEST=/home/hermes/.hermes/plugins/alarm
FIRST=${1:-}

echo "== plugin -> $DEST"
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
tar -C "$HERE" --exclude=tests --exclude=__pycache__ --exclude='*.pyc' --exclude=.pytest_cache -cf - . | tar -C "$STAGE" -xf -
sudo install -d -o hermes -g hermes "$DEST"
sudo rm -rf "$DEST.new" && sudo cp -r "$STAGE" "$DEST.new"
sudo chown -R hermes:hermes "$DEST.new" && sudo chmod 755 "$DEST.new/bin/alarm"
sudo rm -rf "$DEST.old" && sudo mv "$DEST" "$DEST.old" && sudo mv "$DEST.new" "$DEST" && sudo rm -rf "$DEST.old"
sudo -u hermes mkdir -p /home/hermes/.local/bin
sudo -u hermes ln -sfn "$DEST/bin/alarm" /home/hermes/.local/bin/alarm

# rbpi (and anyone in sudo) gets `alarm` too; it runs as hermes so it reads the same settings.
printf '#!/bin/sh\nexec sudo -n -u hermes HERMES_HOME=/home/hermes/.hermes /home/hermes/.local/bin/alarm "$@"\n' \
  | sudo tee /usr/local/bin/alarm >/dev/null
sudo chmod 755 /usr/local/bin/alarm

if [ "$FIRST" = "--first" ]; then
  echo "== systemd unit + sandbox drop-in"
  sudo install -m 644 "$REPO/deploy/hermes/hermes-alarm.service" /etc/systemd/system/hermes-alarm.service
  sudo install -D -m 644 "$REPO/deploy/hermes/10-clanka-sandbox.conf" /etc/systemd/system/hermes-alarm.service.d/10-clanka-sandbox.conf
  sudo systemctl daemon-reload
  sudo systemctl enable hermes-alarm
  echo "== enable the plugin in Hermes"
  sudo -iu hermes hermes plugins enable alarm || echo "   (enable it by hand: sudo -iu hermes hermes plugins enable alarm)"
  echo "== web page on the tailnet: https://<pi>.<tailnet>.ts.net:8445"
  sudo tailscale serve --bg --https=8445 8792 || echo "   (run by hand: sudo tailscale serve --bg --https=8445 8792)"
fi

echo "== restart hermes-alarm"
sudo systemctl restart hermes-alarm
sleep 1
curl -sf --max-time 3 http://127.0.0.1:8792/api/health && echo
echo "Done. Restart the voice surface so its CLI loads the plugin: sudo systemctl restart hermes-voice"
