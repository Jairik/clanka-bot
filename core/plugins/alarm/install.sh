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

install_rt() {
  # Real-time PipeWire at every boot (see deploy/hermes/60-clanka-rt.conf). Takes effect when
  # PipeWire next starts; the group needs a new user session (a reboot) to apply.
  echo "== PipeWire real-time + mlock"
  install -D -m 644 "$REPO/deploy/hermes/60-clanka-rt.conf" "$HOME/.config/pipewire/pipewire.conf.d/60-clanka-rt.conf" || return 1
  if id -nG | tr ' ' '\n' | grep -qx pipewire; then
    echo "   $(id -un) is in the pipewire group"
  else
    sudo usermod -aG pipewire "$(id -un)" || return 1
    echo "   added $(id -un) to the pipewire group (applies after the next reboot)"
  fi
}

install_aec() {
  # rbpi's filter-chain.service hosts the echo canceller; restarting it leaves the main PipeWire alone.
  install_rt || return 1
  echo "== echo-cancel filter (clanka_aec_source)"
  export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
  install -D -m 644 "$REPO/deploy/hermes/60-clanka-aec.conf" "$HOME/.config/pipewire/filter-chain.conf.d/60-clanka-aec.conf" || return 1
  systemctl --user enable filter-chain.service || return 1
  systemctl --user restart filter-chain.service || return 1
  sleep 2
  pactl list short sources | grep -q clanka_aec_source || { echo "   clanka_aec_source missing"; return 1; }
  echo "   clanka_aec_source is up (reference: the default speaker's monitor)"
}

if [ "$FIRST" = "--aec" ]; then
  install_aec
  exit $?
fi

STAGE=$(mktemp -d)
MODEL_TMP=$(mktemp -d)
trap 'rm -rf "$STAGE" "$MODEL_TMP"' EXIT

echo "== plugin -> $DEST"
tar -C "$HERE" --exclude=tests --exclude=skills --exclude=__pycache__ --exclude='*.pyc' --exclude=.pytest_cache -cf - . | tar -C "$STAGE" -xf -
chmod -R a+rX "$STAGE"
# Everything under /home/hermes happens as hermes. Root never creates, copies, chowns or chmods a
# path there: hermes could have swapped it for a symlink to /etc.
sudo -u hermes sh -eu -c '
  dest=$1 stage=$2
  rm -rf "$dest.new" "$dest.old"
  cp -R "$stage" "$dest.new"
  chmod 755 "$dest.new/bin/alarm"
  if [ -e "$dest" ] || [ -L "$dest" ]; then mv "$dest" "$dest.old"; fi
  mv "$dest.new" "$dest"
  rm -rf "$dest.old"
  mkdir -p /home/hermes/.local/bin
  ln -sfn "$dest/bin/alarm" /home/hermes/.local/bin/alarm
' sh "$DEST" "$STAGE"

# The plugin's Hermes skills (morning-debrief, wake-routines). Each is seeded once: after that it
# belongs to the user, who edits it in Hermes ("edit the morning-debrief skill ..."), so an update
# never overwrites it.
for seed in "$HERE"/skills/*/SKILL.md; do
  name=$(basename "$(dirname "$seed")")
  SKILL_DEST=/home/hermes/.hermes/skills/productivity/$name
  if ! sudo -u hermes sh -c 'test -e "$1" || test -L "$1"' sh "$SKILL_DEST/SKILL.md"; then
    echo "== Hermes skill $name -> $SKILL_DEST"
    # Written whole to a temp file, then moved into place: an interrupted install never leaves a
    # half-written skill that later runs would keep. mv -n never replaces a file or symlink.
    sudo -u hermes sh -eu -c '
      umask 022; mkdir -p "$1"; tmp=$(mktemp "$1/.SKILL.md.XXXXXX")
      cat > "$tmp"; chmod 644 "$tmp"; mv -n "$tmp" "$1/SKILL.md"; rm -f "$tmp"
    ' sh "$SKILL_DEST" < "$seed"
  else
    echo "== Hermes skill $name already at $SKILL_DEST (kept)"
  fi
done

# rbpi (and anyone in sudo) gets `alarm` too; it runs as hermes so it reads the same settings.
printf '#!/bin/sh\nexec sudo -n -u hermes HERMES_HOME=/home/hermes/.hermes /home/hermes/.local/bin/alarm "$@"\n' \
  | sudo tee /usr/local/bin/alarm >/dev/null
sudo chmod 755 /usr/local/bin/alarm

# The "stop" listener: a small venv (the daemon itself stays stdlib-only) and a ~13 MB keyword model.
if ! sudo -u hermes "$VENV/bin/python" -c "import sherpa_onnx, sentencepiece, numpy" 2>/dev/null; then
  echo "== stop listener venv -> $VENV"
  sudo -u hermes mkdir -p "$DATA"
  sudo -u hermes /usr/bin/python3 -m venv "$VENV"
  sudo -u hermes "$VENV/bin/pip" install --quiet --disable-pip-version-check \
    sherpa-onnx==2.0.4 sentencepiece==0.2.3 numpy==2.4.6
fi
model_ok() {
  sudo -u hermes sh -c 'cd "$1" 2>/dev/null && [ -s tokens.txt ] && [ -s bpe.model ] &&
    ls encoder-*.onnx decoder-*.onnx joiner-*.onnx >/dev/null 2>&1' sh "$DATA/kws/$KWS_NAME"
}
if ! model_ok; then
  echo "== keyword model -> $DATA/kws"
  # Downloaded and checked in rbpi's temp dir, then streamed to tar: hermes can't swap the file
  # between the checksum and the extraction.
  curl -fsSL -o "$MODEL_TMP/model.tar.bz2" "$KWS_URL"
  echo "$KWS_SHA256  $MODEL_TMP/model.tar.bz2" | sha256sum -c --quiet
  sudo -u hermes sh -eu -c '
    rm -rf "$1/kws.new"; mkdir -p "$1/kws" "$1/kws.new"
    tar -C "$1/kws.new" -xjf - --no-same-owner
    rm -rf "$1/kws/$2"; mv "$1/kws.new/$2" "$1/kws/$2"; rm -rf "$1/kws.new"
  ' sh "$DATA" "$KWS_NAME" < "$MODEL_TMP/model.tar.bz2"
  model_ok || { echo "keyword model is incomplete after extraction" >&2; exit 1; }
fi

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
  # Optional: without it alarms use the default speaker and voice stop stays off. Never blocks the rest.
  install_aec || echo "   WARNING: echo cancellation isn't set up; voice stop stays off. Retry: sh $0 --aec"
fi

echo "== restart hermes-alarm"
sudo systemctl restart hermes-alarm
sleep 1
curl -sf --max-time 3 http://127.0.0.1:8792/api/health && echo
echo "Done. If the Hermes tools changed, restart the surfaces that load plugins at start: sudo systemctl restart hermes-voice 'hermes-gateway-*' (the gateway also serves chats and hermes -z)"
