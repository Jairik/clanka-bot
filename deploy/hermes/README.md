# Hermes on the Pi, bare

Hermes runs directly on the Pi as the `hermes` user, installed and updated by
Hermes's own tooling. Docker is only used for the services Hermes doesn't
replace (`soloist`, `web-search`). See [ADR-0009](../../docs/adr/0009-hermes-is-the-core.md).

| Piece | Where |
| --- | --- |
| Install (git checkout + pinned venv) | `/home/hermes/.hermes/hermes-agent` |
| `HERMES_HOME` (config, `.env`, memory, sessions, skills) | `/home/hermes/.hermes` |
| Agent workspace (`terminal.cwd`) and write-safe roots | `/home/hermes/workspace:/home/hermes/.hermes` |
| Gateway: API `127.0.0.1:8642`, Webapp `127.0.0.1:9120`, cron, platforms | `hermes-gateway-<id>.service` (Hermes-generated) + `10-clanka-sandbox.conf` |
| Voice: wake → STT → agent → TTS on the Pi mic and speaker | `hermes-voice.service` (Hermes CLI wake surface in tmux) |
| Webapp on the tailnet | `tailscale serve --bg --https=8443 9120` |

## Sandbox

`hermes` has a password and is in `sudo`, so you can log in and install
things. The services can't use that: `10-clanka-sandbox.conf` sets
`NoNewPrivileges` (sudo refuses), hides every other home (`ProtectHome=tmpfs`),
makes the OS read-only, and `hermes` is not in the `docker` group. The agent
can reach only `/home/hermes`. Its file-write tools now also cover
`/home/hermes/.hermes` for persona, memories and skills, but Hermes itself
still refuses `.env`, token, vault, pairing and SSH paths.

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
`HERMES_WRITE_SAFE_ROOT=/home/hermes/workspace:/home/hermes/.hermes`,
and the provider keys.
`web-search` publishes `127.0.0.1:8888` through the Pi's local
`docker-compose.override.yml`; the same override must publish the Firecrawl
API as `127.0.0.1:3002` (the base Compose file publishes no Firecrawl port).
Set the extract backend explicitly once:

```sh
sudo -iu hermes hermes config set web.extract_backend firecrawl
```

The second write-safe root is deliberate: `SOUL.md`, memories and skills live
in `HERMES_HOME`, so the agent can maintain them without a separate mount or
manual copy. Hermes still hard-denies writes to `.env`, OAuth/token files,
`vault/`, `mcp-tokens/`, `pairing/` and `~/.ssh` inside these roots. One
consequence: `config.yaml` and the installed `hermes-agent` checkout are
agent-writable, so a prompt-injected page could change model or tool settings,
or edit the running code, through the file tools; the OS sandbox, the
tailnet-only Webapp and the provider pins remain the outer boundary. Keep the
install set to the stable channel and review `git status` in
`HERMES_HOME/hermes-agent` after agent sessions that touch files.

Webapp sign-in: as `hermes`, run `hermes webapp password` (it prompts for the
password and stores only a scrypt hash in `config.yaml`), then
`sudo systemctl restart 'hermes-gateway-*'`. Don't set
`HERMES_DASHBOARD_BASIC_AUTH_*` in `.env`: those override the hash.

Voice config, set with `hermes config set`:

```yaml
wake_word: {enabled: true, surface: cli, provider: openwakeword, phrase: clanker,
            sensitivity: 0.7, start_new_session: false,
            openwakeword: {model: /home/hermes/.hermes/wake/clanker.tflite}}
stt: {provider: local, local: {model: base}}   # faster-whisper
tts: {provider: piper}                          # en_US-lessac-medium
```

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
