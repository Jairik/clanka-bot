# Hermes on the Pi, bare

Hermes runs directly on the Pi as the `hermes` user, installed and updated by
Hermes's own tooling. Docker is only used for the services Hermes doesn't
replace (`soloist`, `web-search`). See [ADR-0009](../../docs/adr/0009-hermes-is-the-core.md).

| Piece | Where |
| --- | --- |
| Install (git checkout + pinned venv) | `/home/hermes/.hermes/hermes-agent` |
| `HERMES_HOME` (config, `.env`, memory, sessions, skills) | `/home/hermes/.hermes` |
| Agent workspace (`terminal.cwd`) and write-safe roots | `/home/hermes/workspace:/home/hermes/.hermes/SOUL.md:/home/hermes/.hermes/memories:/home/hermes/.hermes/skills` |
| Gateway: API `127.0.0.1:8642`, Webapp `127.0.0.1:9120`, cron, platforms | `hermes-gateway-<id>.service` (Hermes-generated) + `10-clanka-sandbox.conf` |
| Voice: wake → STT → agent → TTS on the Pi mic and speaker | `hermes-voice.service` (Hermes CLI wake surface in tmux) |
| Webapp on the tailnet | `tailscale serve --bg --https=8443 9120` |
| Lights: MCP `127.0.0.1:8790`, web page `127.0.0.1:8791` | `lights` Compose service; page on the tailnet via `tailscale serve --bg --https=8444 8791` |

## Sandbox

`hermes` has a password and is in `sudo`, so you can log in and install
things. The services can't use that: `10-clanka-sandbox.conf` sets
`NoNewPrivileges` (sudo refuses), hides every other home (`ProtectHome=tmpfs`),
makes the OS read-only, and `hermes` is not in the `docker` group. The agent
can reach only `/home/hermes`. Its file-write tools cover the workspace plus
`SOUL.md`, `memories/` and `skills/` in `HERMES_HOME`; everything else there,
including `config.yaml` and the `hermes-agent` checkout, stays out of reach of
the file tools.

Checked on 2026-12-10 from inside the gateway's namespace: `sudo` refused,
Docker socket denied, `/home/rbpi` absent, `/etc` read-only, workspace writable.

## Audio

PipeWire stays in `rbpi`'s session, which owns the Echo Dot Bluetooth role
config. `50-clanka-shared.conf` adds a second Pulse socket at
`/run/clanka-audio/native`, a directory owned by group `audio`
(`clanka-audio.tmpfiles.conf`). The units set `PULSE_SERVER` to it. The
`hermes` user's own PipeWire units are masked so its lingering session never
competes for the devices.

## First install

Run as `rbpi`:

```sh
sudo useradd -m -s /bin/bash -G sudo,audio hermes && sudo passwd hermes
sudo loginctl enable-linger hermes && sudo chmod 750 /home/hermes
sudo -u hermes XDG_RUNTIME_DIR=/run/user/$(id -u hermes) systemctl --user mask --now \
  pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service wireplumber.service filter-chain.service
sudo apt-get install -y libportaudio2

# Shared Pulse socket
sudo cp clanka-audio.tmpfiles.conf /etc/tmpfiles.d/clanka-audio.conf && sudo systemd-tmpfiles --create
install -D 50-clanka-shared.conf ~/.config/pipewire/pipewire-pulse.conf.d/50-clanka-shared.conf
systemctl --user restart pipewire-pulse && (cd ~/clanka-bot && docker compose restart soloist)

# Hermes, stable channel, no browser or computer-use driver
sudo -iu hermes bash -c 'curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh \
  | bash -s -- --channel stable --non-interactive --skip-browser --skip-computer-use --no-gateway-service'
sudo -iu hermes hermes pm install --extra voice --extra piper --extra wake-openwakeword

# Gateway service (Hermes writes the unit), then the sandbox drop-in
sudo HERMES_HOME=/home/hermes/.hermes /home/hermes/.local/bin/hermes gateway install \
  --system --run-as-user hermes --no-start-now --start-on-login
U=$(systemctl list-unit-files --no-legend 'hermes-gateway-*' | awk '{print $1}')
sudo install -D 10-clanka-sandbox.conf /etc/systemd/system/$U.d/10-clanka-sandbox.conf

# Voice
sudo install -D -o hermes -g hermes ~/clanka-bot/wakeword/models/clanker.tflite /home/hermes/.hermes/wake/clanker.tflite
echo 'export TMUX_TMPDIR=$HOME/.hermes/run' | sudo -u hermes tee -a /home/hermes/.profile
sudo cp hermes-voice.service /etc/systemd/system/
sudo install -D 10-clanka-sandbox.conf /etc/systemd/system/hermes-voice.service.d/10-clanka-sandbox.conf
sudo systemctl daemon-reload && sudo systemctl enable --now $U hermes-voice
```

`HERMES_HOME/.env` also needs `API_SERVER_ENABLED=true`,
`API_SERVER_HOST=127.0.0.1`, `API_SERVER_PORT=8642`,
`SEARXNG_URL=http://127.0.0.1:8888`,
`FIRECRAWL_API_URL=http://127.0.0.1:3002`,
`HERMES_WRITE_SAFE_ROOT=/home/hermes/workspace:/home/hermes/.hermes/SOUL.md:/home/hermes/.hermes/memories:/home/hermes/.hermes/skills`,
and the provider keys.
`web-search` publishes `127.0.0.1:8888` through the Pi's local
`docker-compose.override.yml`; the same override must publish the Firecrawl
API as `127.0.0.1:3002` (the base Compose file publishes no Firecrawl port).
Set the extract backend explicitly once:

```sh
sudo -iu hermes hermes config set web.extract_backend firecrawl
```

The extra write-safe roots are deliberately narrow: Hermes accepts exact file
paths as roots, so the agent can maintain its persona, memories and skills
without `config.yaml`, `cron/`, `hooks/`, `plugins/` or the `hermes-agent`
checkout becoming writable through the file tools. The terminal tool is not
path-confined, so the OS sandbox remains the outer boundary.

Webapp sign-in: as `hermes`, run `hermes webapp password` (it prompts for the
password and stores only a scrypt hash in `config.yaml`), then
`sudo systemctl restart 'hermes-gateway-*'`. Don't set
`HERMES_DASHBOARD_BASIC_AUTH_*` in `.env`: those override the hash.

Voice config, set with `hermes config set`:

```yaml
wake_word: {enabled: true, surface: cli, provider: openwakeword, phrase: hey hermes,
            sensitivity: 0.8, confirmation_frames: 4, start_new_session: false,
            openwakeword: {model: hey_hermes}}   # bundled model
stt:
  provider: parakeet                            # clanka-stt below
  providers:
    parakeet:
      type: command
      command: curl -sf --max-time 30 --data-binary @{input_path} http://127.0.0.1:8178/transcribe
      timeout: 40
tts: {provider: piper}                          # en_US-lessac-medium
voice:
  # Room noise here is ~370-450 RMS; the default 200 never counts as silence.
  silence_threshold: 800
  silence_duration: 1.2            # default 3.0s of dead air before transcribing
  max_recording_seconds: 30        # keep comfortably under the STT curl --max-time
```

The nested `stt.providers.*` keys need `hermes config set --force`. The
custom `clanker.tflite` model also works; it needs `confirmation_frames: 1`
because the word is too short to hold three frames. `wake_word.sensitivity` is the
openWakeWord score threshold (`0..1`): higher is stricter and reduces false wakes.
`confirmation_frames` requires that many consecutive 80 ms frames above it.

### Parakeet STT (`clanka-stt`)

Hermes's command STT provider starts one process per utterance, so the model
lives in a small loopback service instead:
[`stt/server.py`](stt/server.py) loads Parakeet TDT 0.6B v2 (int8, onnx-asr,
3 threads) once, serves `POST /transcribe` and `GET /health` on
`127.0.0.1:8178`, and runs the transcript through the repo's vocabulary
corrector (`stt/correct.py`), so "Flanker" comes back as "Clanker".
Transcripts are not logged. It uses about 1.1 GiB of RAM and takes about 0.3 s
per short command on the Pi 5.

```sh
cd ~/clanka-bot
sudo install -d /opt/clanka-stt/models
sudo install -m 644 deploy/hermes/stt/server.py deploy/hermes/stt/requirements.txt \
  stt/correct.py stt/vocab.json /opt/clanka-stt/
sudo python3 -m venv /opt/clanka-stt/venv
sudo /opt/clanka-stt/venv/bin/pip install -r /opt/clanka-stt/requirements.txt
sudo /opt/clanka-stt/venv/bin/python -c 'from huggingface_hub import snapshot_download; \
  snapshot_download("istupakov/parakeet-tdt-0.6b-v2-onnx", \
  local_dir="/opt/clanka-stt/models/parakeet-tdt-0.6b-v2", allow_patterns=["config.json", \
  "encoder-model.int8.onnx", "decoder_joint-model.int8.onnx", "nemo128.onnx", "vocab.txt"])'
sudo install -m 644 deploy/hermes/stt/clanka-stt.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now clanka-stt
curl -s 127.0.0.1:8178/health    # ok
```

### Lights

The `lights` container owns BlueZ and publishes two loopback ports. Hermes
calls `lights_list` and `lights_set` on `/mcp` (`:8790`, bearer); the web page
(`:8791`) is a no-login control page for any device on the tailnet.

Copy `LIGHTS_MCP_TOKEN` from `~/clanka-bot/.env` into `/home/hermes/.hermes/.env`
(mode 0600, owner `hermes`), then add to `/home/hermes/.hermes/config.yaml`:

```yaml
mcp_servers:
  lights:
    url: http://127.0.0.1:8790/mcp
    headers:
      Authorization: Bearer ${LIGHTS_MCP_TOKEN}
    timeout: 30
    enabled: true
    tools:
      include: [lights_list, lights_set]
      prompts: false
      resources: false
```

```sh
cd ~/clanka-bot && docker compose --profile lights up -d --build lights
sudo systemctl restart 'hermes-gateway-*' hermes-voice
sudo tailscale serve --bg --https=8444 8791   # https://pi.<tailnet>.ts.net:8444
```

The page controls one light, a chosen group, or a saved preset (one setting
per light, stored in the `lights-state` volume). The service keeps every BLE
light connected while audio is idle, and pauses background reconnects while
the Echo sink is `RUNNING` (read from the shared Pulse socket mounted
read-only; missing audio state fails open). Commands still connect on demand,
and a warm link answers immediately; that also means the vendor phone app
cannot connect while the service runs.

The page has no login: anyone on the tailnet can switch the lights, which is
the same reach the Webapp's tailnet listener already has. It accepts writes
only as `application/json` and sends no CORS headers, so another site cannot
drive it through your browser.

### Voice server for Conduit (`clanka-voice`)

Conduit's "Your speech server" (Classic voice, Local Live, Watch calls) wants
an OpenAI Realtime WebSocket endpoint. [`voice/server.py`](voice/server.py)
is one on `ws://127.0.0.1:8765/v1/realtime`. It holds no model: it sends
committed audio to `clanka-stt` (energy VAD, or the client's commit) and text
to `clanka-tts` (Pocket TTS, :8179), so the Pi keeps one copy of each model.

It is a read-back server, as `conduit_push` expects: a response reads aloud
the text it is given, and a session asking for automatic responses is refused
with `realtime_live_unavailable`, so the plugin runs the turns and Hermes
answers. Keep `drive_turns: false`. Conduit reaches it only through the
plugin's relay on the gateway, so it stays on loopback. A voice name Conduit
sets that `clanka-tts` doesn't know falls back to Hermes's default voice.

```sh
cd ~/clanka-bot
sudo install -d /opt/clanka-voice
sudo install -m 644 deploy/hermes/voice/server.py deploy/hermes/voice/requirements.txt /opt/clanka-voice/
sudo python3 -m venv /opt/clanka-voice/venv
sudo /opt/clanka-voice/venv/bin/pip install -r /opt/clanka-voice/requirements.txt
sudo install -m 644 deploy/hermes/voice/clanka-voice.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now clanka-voice
curl -s 127.0.0.1:8765/health    # ok (both backends up)
# per profile (repeat with -p <profile>):
sudo -iu hermes hermes config set --force voice.speech_server.url ws://127.0.0.1:8765/v1/realtime
sudo -iu hermes hermes config set --force voice.speech_server.drive_turns false
```

Tests: `uv run --no-project --with websockets==15.0.1 --with numpy --with pytest python -m pytest deploy/hermes/voice`.

## Update

Run as `hermes` (`ssh hermes@pi`, or `sudo -iu hermes`):

```sh
hermes update --check     # is there a new stable release?
hermes update --plan      # what would change, without changing anything
hermes update --backup    # full HERMES_HOME zip, pull, deps, config migration, gateway restart
sudo systemctl restart hermes-voice
```

The gateway restart waits for in-flight turns. Pass `--force` to skip the
wait. To roll back, reinstall at the previous commit
(`install.sh --commit <sha>`), then restore the pre-update backup from
`~/.hermes/backups` if the config migration changed something.

## Operate

```sh
sudo journalctl -u 'hermes-gateway-*' -f
sudo -iu hermes tmux -L voice attach     # watch the voice surface; detach with Ctrl-b d
curl -s 127.0.0.1:8642/health
```
