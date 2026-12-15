#!/bin/sh
# Install or update the alarm plugin for bare Hermes on the Pi. Run as rbpi from the repo:
#
#   sh core/plugins/alarm/install.sh            # copy plugin, listener venv + model if missing, restart
#   sh core/plugins/alarm/install.sh --first    # also: unit, sandbox drop-in, enable plugin, tailscale serve,
#                                               #   echo-cancel filter
#   sh core/plugins/alarm/install.sh --aec      # only (re)install the echo-cancel filter
#
# Safe to re-run. Alarms and sounds live in /home/hermes/.hermes/plugin-data/alarm and are never touched.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../../.." && pwd)
DEST=/home/hermes/.hermes/plugins/alarm
FIRST=${1:-}

DATA=/home/hermes/.hermes/plugin-data/alarm
VENV=$DATA/listen-venv
KWS_NAME=sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01
KWS_URL=https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/$KWS_NAME.tar.bz2
KWS_SHA256=f170013b4716e41b62b9bfd809687c207cef798ef9bc6534d524e17af9b6561a

install_aec() {
  # rbpi's filter-chain.service hosts the echo canceller; restarting it leaves the main PipeWire alone.
  echo "== echo-cancel filter (clanka_aec_sink / clanka_aec_source)"
  install -D -m 644 "$REPO/deploy/hermes/60-clanka-aec.conf" "$HOME/.config/pipewire/filter-chain.conf.d/60-clanka-aec.conf"
  systemctl --user restart filter-chain.service
  sleep 2
  XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)} pactl list short sinks | grep -q clanka_aec_sink \
    && echo "   clanka_aec_sink is up" || echo "   WARNING: clanka_aec_sink missing; alarms use the default speaker"
}

if [ "$FIRST" = "--aec" ]; then
  install_aec
  exit 0
fi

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

# The "stop" listener: a small venv (the daemon itself stays stdlib-only) and a ~13 MB keyword model.
if ! sudo -u hermes "$VENV/bin/python" -c "import sherpa_onnx, sentencepiece, numpy" 2>/dev/null; then
  echo "== stop listener venv -> $VENV"
  sudo -u hermes /usr/bin/python3 -m venv "$VENV"
  sudo -u hermes "$VENV/bin/pip" install --quiet --disable-pip-version-check \
    sherpa-onnx==2.0.4 sentencepiece==0.2.3 numpy==2.4.6
fi
if [ ! -f "$DATA/kws/$KWS_NAME/tokens.txt" ]; then
  echo "== keyword model -> $DATA/kws"
  sudo -u hermes mkdir -p "$DATA/kws"
  sudo -u hermes curl -fsSL -o "$DATA/kws/model.tar.bz2" "$KWS_URL"
  echo "$KWS_SHA256  $DATA/kws/model.tar.bz2" | sudo -u hermes sha256sum -c --quiet
  sudo -u hermes tar -C "$DATA/kws" -xjf "$DATA/kws/model.tar.bz2" --no-same-owner
  sudo -u hermes rm -f "$DATA/kws/model.tar.bz2"
fi

if [ "$FIRST" = "--first" ]; then
  install_aec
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
