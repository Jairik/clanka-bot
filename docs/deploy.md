# Deploying the stack

The same Compose stack runs on the dev box and on the Pi. The Pi tracks `main`
and pulls the arm64 images GitHub Actions builds for it (see
[Images from CI](#images-from-ci)); it only builds an image itself when CI has
not published one that matches its checkout. #13 originally had the Pi build
everything, which took 3–30 minutes per commit on its SD card. You can deploy by
running `scripts/deploy.sh` over SSH, or let the Pi do it when `main` moves and
CI is green — see [auto-deploy.md](auto-deploy.md) for the timer, its CI gate
and how to pause it. The checklist below is for provisioning a fresh host.

## Everyday commands

```sh
make doctor      # host, Pulse, disk and key preflight (run before deploy)
make build       # build every service image for this host
make up          # start the stack in the background
make test        # assistant tests + deployment tests
make check       # check compose/Dockerfile deployment conventions
make deploy      # the Pi path: pull, build, start, wait for health, prune
make rollback SHA=<commit>
make prune-images  # reclaim old SHA-tagged images (policy below)
make backup      # stop core, snapshot hermes-home as a 0600 archive, restart
make t06-rehearsal  # disposable smoke/backup/rollback rehearsal (never the Pi)
make build-arm64 # optional QEMU arm64 build of every image (not for latency)
sudo bash scripts/install-deploy-watch.sh  # opt in to the auto-deploy timer (auto-deploy.md)
```

`make deploy` and `scripts/deploy.sh` are the same path.

## What `scripts/deploy.sh` does

**No argument — deploy the current branch**

0. Run `make doctor` (or `scripts/doctor.sh`) to preflight host prerequisites
   (Docker, `.env`, Pulse socket/cookie, runtime dir, exports, disk space,
   Soloist key, D-Bus, git status and Tailscale serve).
1. Refuses to run when the checkout has local changes (tracked or untracked,
   except gitignored files such as `.env`).
2. If HEAD is detached after an earlier rollback, returns to the tracked branch.
3. Runs `git pull --ff-only`; diverged history fails the deploy.
4. Refuses to build when the tracked branch has commits that are not on its
   upstream (for `main`, `origin/main`). A pull on a branch that is *ahead* of
   its upstream says "Already up to date" without moving `HEAD`, so without
   this check the script would build an unpushed local commit. Push or reset
   first; a branch with no upstream is left to `git pull`'s own error.
5. For every active service, makes `clanka/<service>:key-<key>` exist: an image
   already on the host under that key is reused, otherwise
   `ghcr.io/jairik/clanka-bot/<service>:key-<key>` is pulled. A service with no
   published image for its key is built on the host with
   `docker compose build <service>` instead, with a warning. Every image is
   also tagged `clanka/<service>:<sha>` (`GIT_SHA` is `git rev-parse --short
   HEAD`), the per-commit ledger that rollback and the prune read. Then it
   exports `CLANKA_TAG_<SERVICE>=key-<key>` and runs
   `docker compose up -d --no-build --remove-orphans`. Compose recreates a
   container only when its image reference or config changed, so **a commit
   that does not touch a service leaves that container running**: a
   dashboard-only deploy restarts `dashboard-web` and nothing else, and music,
   the wake word and the loaded models carry on. Containers from a different
   service set are removed. If the keys cannot be computed, the variables stay
   unset, Compose falls back to the SHA tag and every service restarts, as
   before.
6. Waits up to `DEPLOY_HEALTH_TIMEOUT` seconds (default 180) for every service
   the active Compose profiles expect (`docker compose config --services`, so
   an inactive Spotify profile is excluded) to be healthy. Each service is
   inspected with `docker compose ps -a -q`, so a container that exited or
   died right after `up` fails the deploy immediately instead of being
   silently omitted by `ps --services`. A transient `unhealthy` that the
   container entered within `DEPLOY_COLD_START_GRACE` seconds (default 150) of its
   own start is re-checked rather than failed, so a slow assistant cold start
   (model rescan, first boot, a loaded Pi) is not reported as a broken deploy;
   a crash-loop (`exited`/`dead`) is always a failure. On failure it exits
   non-zero, prints `docker compose ps` and the logs of the failing service(s).
   The deployed SHA is published only after the health wait and the smoke turn
   both pass.
7. After the health wait, runs `scripts/prune-images.sh` best effort to
   reclaim old image sets (SHA tags, then key tags nothing kept still uses). A
   prune failure warns and never fails an
   otherwise healthy deploy; the policy is under
   [Image retention and disk space](#image-retention-and-disk-space).
8. Because the service list comes from Compose, the script keeps working as the
   stack grows from `assistant` alone to every service in the file.

**The Spotify `soloist` receiver is opt-in.** It lives behind the `spotify`
Compose profile, so a keyless deploy brings up the rest of the stack and waits
on only those services — the receiver never starts or crash-loops. When a
Soloist API key is present (`SOLOIST_API_KEY_FILE` set, or
`~/.cache/clanka/soloist/api-key` non-empty), `deploy.sh` exports
`COMPOSE_PROFILES=spotify`, runs `soloist-setup.sh`, and includes the receiver
in the health wait. For a local Spotify setup without `deploy.sh`, use
`make spotify-up`. `make up` runs the setup with `--optional`, so it skips the
receiver cleanly when there is no key. Both `make up` and `make spotify-up`
run `scripts/deploy.sh --check-audio-owner` before `docker compose up -d`, so
they refuse to start the legacy `assistant` beside a running `voice` or
`lights` service that already owns Pulse/BlueZ.

### Images from CI

`.github/workflows/images.yml` runs on every push to `main` (never on pull
requests) and on demand. It publishes each image as
`ghcr.io/jairik/clanka-bot/<service>:key-<key>`, where the key
(`scripts/image-keys.py`) hashes everything that goes into the image: the
committed files in its build context, its Dockerfile, its resolved build args
and the platform. Only a change to those rebuilds it:

- A service whose key is already published is skipped, so a commit touching
  only `assistant/` builds the assistant and the Dashboard artifact (which share
  that context), and a docs-only commit builds nothing.
  `dashboard-web` is keyed on `assistant/web` alone, so a Go-only change
  skips it too.
- The services that do change build in parallel on native arm64 runners, with
  a per-service layer cache, so the torch install and baked weights are reused
  when only application code moved.
- On the Pi, pulling an unchanged image transfers no layers.

The build args come from `deploy/pi-images.env`, which must match the build
args in the Pi's `.env` (`EMBED_MODEL`, `STT_MODELS`, `TTS_*`). If they
differ, that service's key differs and the Pi builds it locally, which is
correct but slow; update the file in the same change as the Pi's `.env`.

A floating base image tag (`python:3.12-slim`) is not part of the key. Run
the workflow by hand with **rebuild** checked to pick up base image fixes, or
bump `KEY_VERSION` in `scripts/image-keys.py`.

The packages must be readable by the Pi: make each `clanka-bot/<service>`
package public under the repository's Packages settings, or run
`docker login ghcr.io` on the Pi with a token that has `read:packages`.
Without access the Pi falls back to building locally. `DEPLOY_REGISTRY=`
(empty) turns the registry off entirely.

**With a commit — rollback without rebuilding**

```sh
scripts/deploy.sh <sha>      # or: make rollback SHA=<sha>
```

1. Same dirty-tree refusal, then remembers the original branch/commit and
   checks the requested commit out (detached).
2. Verifies that every `clanka/<service>:<sha>` image named by that commit's
   Compose file already exists locally. It never computes or restores
   content-key tags: every `CLANKA_TAG_*` variable is cleared, so Compose
   resolves each service straight to the historical SHA tag. If an image is
   missing, or another precondition fails before the container transition, the
   original branch/commit is checked out again.
3. When the rollback target is the legacy assistant generation and the newer
   stack still has the staged `voice` bridge or `lights` service running,
   those containers are stopped before the single-audio-owner check, so the
   legacy `assistant` starts with no competing Pulse/BlueZ owner.
4. Scopes inventory, stops, and abort cleanup to the active Compose project
   (refusing before stopping anything if another Compose project owns `voice`
   or `lights`), detects and preserves `docker-compose.voice.yml` for source
   inventory and same-generation rollbacks while dropping it cleanly for legacy
   targets without the overlay, and captures each running container's immutable
   `.Image` ID. Runs a provisional
   `docker compose up -d --no-build --remove-orphans=false` so target SHA-tagged
   images are reused while stopped staged containers stay preserved through
   `wait_for_health` and `scripts/smoke.sh`. A skipped smoke turn (such as a
   legacy commit with `ASSISTANT_DASHBOARD_OWNER` unset) fails closed unless
   `DEPLOY_SMOKE=0` is passed explicitly. Only after health and smoke pass does
   rollback prune obsolete orphans with
   `docker compose up -d --no-build --remove-orphans`, advance the ledger, and
   run best-effort image pruning. If the provisional `up`, health wait, or smoke
   fails, the exit handler restores the original Git ref, Compose files, and
   profiles, stops any newly started competing `assistant` in this project,
   reapplies the original generation's shared dependency services (`wakeword`,
   `stt`, `tts`, `core`, `web-search`) using an ephemeral override pinning their
   immutable `.Image` IDs with `--pull never` and verifies them ready, and then
   restarts or reconciles the original audio owners.

The next plain `make deploy` switches back to the tracked branch and pulls;
that branch must not have unpushed commits, or the deploy refuses to build
them.

Tuning and diagnostics:

```sh
DEPLOY_HEALTH_TIMEOUT=180 scripts/deploy.sh   # slower models on the Pi
DEPLOY_COLD_START_GRACE=150 scripts/deploy.sh # tolerate a slow assistant cold start (s)
DEPLOY_KEEP_IMAGES=5 make prune-images        # keep more rollback sets
docker compose ps
docker compose logs -f <service>
```

## Pi provisioning checklist

Pi OS Lite, Docker and Tailscale by hand; no Ansible or cloud-init. Raspberry Pi
OS Lite (64-bit) is assumed; the default audio stack on Trixie is unconfirmed
(see [#7](https://github.com/Jairik/clanka-bot/issues/7)).

Hardware: Pi 5, a plugged-in USB mic, and the Echo Dot over Bluetooth for
output. Only the `assistant` container mounts the audio socket (ADR-0001); the
ML services never touch audio devices.

### Base system

- [ ] Flash Raspberry Pi OS Lite (64-bit); set hostname, user, SSH key and
      network in Raspberry Pi Imager.
- [ ] Boot, then update and reboot:
      `sudo apt update && sudo apt full-upgrade -y && sudo reboot`
- [ ] Set the timezone to match `.env`:
      `sudo timedatectl set-timezone <Area/City>`. The assistant reads the live
      `timezone` setting first, then `config.yaml`'s `timezone`, then `TZ`, and
      logs a startup warning when the effective zone is UTC. It never infers a
      zone from the public IP.
- [ ] Confirm the Pi 5's 16K pages: `getconf PAGE_SIZE` prints `16384`.

### Docker

- [ ] Install Docker Engine and the Compose plugin, then enable it at boot:

      ```sh
      curl -fsSL https://get.docker.com | sh
      sudo usermod -aG docker "$USER"   # log out and back in
      sudo systemctl enable --now docker
      docker compose version
      ```

- [ ] Enable lingering for the deploy user so the PipeWire/Pulse session exists
      at boot without a login. The `clanka-deploy` systemd timer runs as this
      user with **no** session, so `/run/user/<uid>` (and the Pulse socket it
      holds) only appears while the user's session is lingering. Without it, a
      headless reboot starts the audio containers against a missing socket and
      the assistant comes up deaf:

      ```sh
      sudo loginctl enable-linger "$USER"
      ```

      The timer unit exports `XDG_RUNTIME_DIR=/run/user/<uid>` for this user, so
      Compose's `${XDG_RUNTIME_DIR:-/run/user/1000}/pulse` Pulse mount resolves
      to the right path instead of silently assuming UID 1000. The same holds for
      a manual `docker compose up` over SSH: the login session sets
      `XDG_RUNTIME_DIR`, but verify it is present (`echo $XDG_RUNTIME_DIR`) and
      that `$XDG_RUNTIME_DIR/pulse/native` is a socket before deploying.

### Remote access

- [ ] Install Tailscale and join the tailnet:

      ```sh
      curl -fsSL https://tailscale.com/install.sh | sh
      sudo tailscale up
      tailscale ip -4
      ```

- [ ] SSH in over the Tailscale address (do not expose SSH to the LAN/WAN).
      `systemctl enable docker` plus `restart: unless-stopped` covers reboots;
      there are no custom systemd units.

### Dashboard over Tailscale

The Dashboard is a separate listener served by `assistant`. Its React app ships
as its own SHA-tagged artifact (`dashboard-web`, below) that the assistant
proxies on the same origin; the same build is also embedded in the binary, so a
stopped artifact still serves a working page and nothing needs the internet at
runtime. It is **off** until a Tailscale owner is configured, and it is meant to
be reached only through `tailscale serve`, never published to the LAN or the
internet.

1. **Set the owner.** Put the exact login from `tailscale status --json` (or the
   admin console) in `.env`, and keep the loopback port unless it clashes:

   ```sh
   ASSISTANT_DASHBOARD_PORT=8082
   ASSISTANT_DASHBOARD_OWNER=you@example.com
   # The exact Host tailscale serve sends, without a scheme or path.
   ASSISTANT_DASHBOARD_HOSTS=pi.tailnet-name.ts.net
   ```

   Then deploy or restart the assistant container. An empty owner disables the
   listener. `ASSISTANT_DASHBOARD_HOSTS` is required for serve: the handler
   rejects any Host outside that exact list, so a DNS-rebinding page cannot
   borrow the owner identity. It fails closed when empty (only a loopback Host
   is accepted) and logs the setup instruction. Wildcards are rejected, and
   loopback names stay allowed so the local curl smoke test keeps working. If
   you change `ASSISTANT_DASHBOARD_PORT`, use the same port in the
   `tailscale serve` command below. `assistant/config.yaml` documents
   `dashboard.owner`, `addr`, `hosts` and `health_timeout`.

2. **Enable HTTPS on the tailnet** if it is not already on. `tailscale serve`
   provisions the certificate for the Pi's `*.ts.net` name.

3. **Proxy the loopback port from the Pi host**, not from inside a container:

   ```sh
   tailscale serve --bg 8082
   tailscale serve status
   ```

   Serve sends `https://<pi-name>.<tailnet>.ts.net/` to
   `http://127.0.0.1:8082`; opening that URL from any device in the tailnet
   shows the Dashboard home. HTTPS also unlocks the browser microphone.

4. **Limit the port to the owner in the tailnet policy.** Serve traffic is
   subject to the ACL at the destination port, 443. A grant scoped to the Pi's
   host alias does that, for example:

   ```json
   {
     "hosts": {
       "pi": "100.x.y.z"
     },
     "grants": [
       {
         "src": ["you@example.com"],
         "dst": ["pi"],
         "ip": ["tcp:443"]
       }
     ]
   }
   ```

   If a broader rule already lets other members reach port 443 on the Pi, this
   port is not isolated; narrow or remove that rule. Do not use
   `tailscale funnel`: public traffic has no Tailscale identity headers, and the
   Dashboard rejects it.

**How the loopback boundary works.** Compose publishes the Dashboard on
`127.0.0.1:8082` on the host and sets `ASSISTANT_DASHBOARD_ADDR=:8082` inside
the container. Docker cannot reach a listener bound to `127.0.0.1` *inside* a
container through a published port, so the container binds all interfaces just
as the debug entry does. The host publication is still loopback-only. The
handler refuses any request whose source is not loopback or the container's
default gateway (the host) before it reads identity headers, and it ignores
`X-Forwarded-For`. A LAN or tailnet client that somehow reaches the port
directly therefore cannot authenticate by sending its own
`Tailscale-User-Login`. Never add a LAN/WAN port mapping for 8082.

`tailscale serve` strips client-supplied `Tailscale-*` headers and adds the
authenticated `Tailscale-User-Login`. The Dashboard first requires the Host to
be the configured `ASSISTANT_DASHBOARD_HOSTS` entry (or loopback), then requires
exactly one identity header matching the configured owner; other hosts,
identities, missing headers, duplicate headers and tagged devices are refused
with 403. The Spotify OAuth callback uses the same host and its own state and
binding-cookie checks.

Check the listener locally:

```sh
# No identity header: rejected.
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8082/health

# The configured owner: 200 and the Health page.
curl -s -H 'Tailscale-User-Login: you@example.com' http://127.0.0.1:8082/health | head
```

The second command is only a local smoke test; from another device use the
HTTPS `*.ts.net` URL, which carries the real identity.

### Hermes Webapp over Tailscale (T-03 staging)

The stock Webapp listens on `127.0.0.1:9120`. Serve it at `/` on
HTTPS port 8443 during staging so the legacy Dashboard can keep port 443.
The independently authenticated API stays on `127.0.0.1:8642`.

1. In the Pi's private `.env`, set the exact HTTPS origin and stable Webapp
   credentials. The browser uses these credentials for sign-in.

   ```dotenv
   # Set the Webapp origin and its own sign-in credentials.
   CLANKA_CORE_WEBAPP_PUBLIC_URL=https://<pi-name>.<tailnet>.ts.net:8443
   CLANKA_CORE_WEBAPP_USERNAME=owner
   CLANKA_CORE_WEBAPP_PASSWORD=<webapp password>
   CLANKA_CORE_WEBAPP_SECRET=<stable random secret>
   ```

   The entrypoint saves a nonempty URL as `webapp.public_url` in the Hermes
   home. This gives the reverse proxy's WebSocket origin an explicit match.
   An empty value preserves the durable setting. To clear an old value,
   remove it from the durable config and restart core with the variable empty.

2. Start core and check the Webapp and API authentication from the Pi. Keep
   the API bearer in the voice bridge's private environment.

   ```sh
   # Expect true and ["basic"] from the Webapp, and 401 from the API.
   curl -fsS http://127.0.0.1:9120/api/status | jq '.auth_required, .auth_providers'
   curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8642/v1/models
   ```

3. Scope `tcp:8443` in the tailnet policy to the owner and the Pi. Check
   existing grants for broader matches. Keep the 443 Dashboard policy in
   place. [Tailscale grants](https://tailscale.com/docs/features/access-control/grants)

   ```jsonc
   // Merge the Pi alias and this owner grant into the existing policy.
   {
     "hosts": {"pi": "100.x.y.z"},
     "grants": [
       {"src": ["you@example.com"], "dst": ["pi"], "ip": ["tcp:8443"]}
     ]
   }
   ```

4. Add the Webapp-only route on the Pi. Open its HTTPS URL from the owner's
   device and sign in. If the name fails to resolve, check that the client
   accepts tailnet DNS or can resolve the Serve name through its configured
   resolver. [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve)

   ```sh
   # Publish the Webapp root on the dedicated HTTPS port.
   tailscale serve --bg --https=8443 http://127.0.0.1:9120
   tailscale serve status
   ```

5. Open the voice chat from the **Chats** sidebar after its first turn. If the
   page was already open, reload once. The generated title comes from the
   first turn. A cold hash link can fall back to Welcome. The sidebar opens
   the API-owned session, and browser input during an active reply queues in
   the same chat.

6. Open **Agents → Hermes → Skills** or **Actions** for tools, and **Routines**
   for cron jobs. Open the right sidebar and choose **Files**. If the panel
   asks for a project, choose **Open folder** and select `/workspace`. Hermes
   keeps the durable home outside the Webapp file root.

7. Remove the staged Webapp route and verify that the legacy 443 listener
   still appears. Keep Serve scoped to the tailnet and the Webapp target.

   ```sh
   # Remove this route by its original port and target.
   tailscale serve --bg --https=8443 http://127.0.0.1:9120 off
   tailscale serve status
   ```

[Local and Pi verification](evidence/t03-hermes-webapp.md)

### Hermes integrations (T-04)

The four integrations require explicit opt-in on a fresh Hermes home. Keep
credentials in the private Compose environment. Core stores its own values
in the durable `$HERMES_HOME/.env` with mode 0600. Spotify uses Hermes's
`auth.json` store. The legacy service keeps its own credentials.

| Integration | Opt-in | Credential and surface |
| --- | --- | --- |
| GitHub | `CLANKA_GITHUB_MCP_ENABLED=true` | Fine-grained PAT in `CLANKA_GITHUB_MCP_TOKEN`, read-only and limited to the repositories Hermes may read. The official hosted endpoint runs `/readonly` with `X-MCP-Readonly`; Hermes registers only the tools in `core/provision.py`. |
| Spotify | `CLANKA_SPOTIFY_ENABLED=true` | The official plugin's PKCE login in the Hermes home, with the app's client ID in `CLANKA_SPOTIFY_CLIENT_ID`. The receiver keeps its own Soloist key in `~/.cache/clanka/soloist`; the two credentials are never shared. |
| Lights | `CLANKA_LIGHTS_ENABLED=true` and a 16+ byte `LIGHTS_MCP_TOKEN` | The saved BLE JSON in `CLANKA_LIGHTS_DEVICES`; optional OpenRGB controllers in `CLANKA_LIGHTS_OPENRGB_DEVICES` (see [openrgb.md](openrgb.md)). The bearer is private to `core-lights`. |
| ntfy | `CLANKA_NTFY_ENABLED=true` and a configured `CLANKA_NTFY_TOPIC` | Optional server-issued `CLANKA_NTFY_TOKEN`; the topic is the channel identity. |

Once provisioned, the integration settings stay in the durable home. To
disable one, clear its Compose opt-in and remove or disable its registration
in Hermes. For ntfy, also clear its native topic settings in the durable
`.env` before restarting.

#### GitHub: scoped read

1. Create a **fine-grained** personal access token for only the repositories
   Hermes should read. Repository permissions: **Contents: Read-only**,
   **Issues: Read-only**, **Pull requests: Read-only**, **Metadata:
   Read-only**. Do not grant write permissions; the server is also pinned to
   read-only mode.
2. Set `CLANKA_GITHUB_MCP_ENABLED=true` and `CLANKA_GITHUB_MCP_TOKEN` in the
   private `.env`, then recreate core. The generated registration points at
   `https://api.githubcopilot.com/mcp/readonly` and sends only
   `get_me`, `get_file_contents`, `search_repositories`, `search_code`,
   `search_issues`, `list_issues`, `issue_read`, `list_pull_requests` and
   `pull_request_read`.
3. Verify from the Webapp with a request such as "list the open issues in
   <owner>/<repo>". The tool card must show a read tool and the reply must not
   contain the token.
   `docker compose exec core /opt/hermes/.venv/bin/hermes mcp test github`
   lists the server surface (the bearer is redacted).

The core container is the sandbox; the token is in its durable `.env`, not in
`config.yaml` or the Webapp. A leaked reply token is a bug in a tool result,
not a supported configuration.

#### Spotify: supported plugin route

The pinned official plugin is vendored at the catalog revision
`f814c83d070944b376f16b20379867d64cef3d4b` under `core/plugins/spotify`. On
first boot with `CLANKA_SPOTIFY_ENABLED=true` it is seeded into
`$HERMES_HOME/plugins/spotify` and the `spotify` toolset is added to
the Webapp and voice API toolsets. Hermes uses `SPOTIFY_DEVICE_NAME` as
the default receiver when it is first provisioned. Existing plugin files
and an explicitly configured default receiver take precedence.

1. Create a Spotify developer app with redirect URI
   `http://127.0.0.1:43827/spotify/callback` and **Web API** checked.
2. Set `CLANKA_SPOTIFY_ENABLED=true`, `CLANKA_SPOTIFY_CLIENT_ID` and, if you
   registered a different URI, `CLANKA_SPOTIFY_REDIRECT_URI`.
3. Log in once. The login is a loopback PKCE flow, so run it on the host
   network while the gateway is stopped:

   ```sh
   # Resolve names once; the core volume is <project>_hermes-home.
   compose_project="$(docker compose config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')"
   core_image="$(docker compose config --images core)"
   docker compose stop core
   ssh -N -L 43827:127.0.0.1:43827 <pi> &   # from the owner's laptop
   docker run --rm -it --network host \
     -v "${compose_project}_hermes-home:/opt/data" \
     -e HERMES_HOME=/opt/data \
     --entrypoint /opt/hermes/.venv/bin/hermes \
     "$core_image" spotify login --no-browser
   docker compose start core
   ```

   `hermes spotify status` from the same one-shot invocation shows the token
   state. The refresh token lives in `$HERMES_HOME/auth.json`; Soloist's key
   and data stay under its own private host directory. Do not copy one into
   the other. Stop the SSH forward when the login is done.
4. Pair Soloist once (legacy section above) and leave the `spotify` Compose
   profile active so the receiver is up. The plugin's `spotify_devices list`
   must show the `SPOTIFY_DEVICE_NAME` receiver. Playback commands transfer to
   it and use Spotify's Web API; the receiver plays through the shared Pulse
   sink.
5. While a reply is speaking, start a track from the Webapp. The voice bridge
   watches Pulse for a new sink-input and lowers it through the same local
   ducker (25% by default) even though the stream appeared after the duck
   began. The core never controls Pulse. See
   [voice.md](voice.md#late-stream-ducking).

#### Lights: one resident process

The `lights` service replaces the Go assistant's per-write Python helper with
one long-lived Bleak process. It keeps the same Lotus/HappyLighting wire
formats, saved-device validation, 14-second shared write budget, idle
connection release and one-shot reconnect. It is the only new-stack service
with the host BlueZ system bus, and `scripts/check-compose.sh` fails if another
service adds that mount.

1. Use the [operator scan](ble-lights.md#hermes-operator-scan-and-saved-devices)
   to select and confirm controllers, or copy the legacy Dashboard's
   `lights.devices` JSON array into `CLANKA_LIGHTS_DEVICES`.
2. Generate a service-local bearer (`openssl rand -hex 32`) into
   `LIGHTS_MCP_TOKEN`; keep it out of git. Set
   `CLANKA_LIGHTS_ENABLED=true`. The service is behind the `lights` Compose
   profile so a machine without BlueZ never requests the host bus: enable it
   with `COMPOSE_PROFILES=lights bash scripts/voice-staging.sh up`. This stops
   the legacy assistant before lights attaches to BlueZ.
3. Check the staged service. The endpoint stays on its internal network. Use
   `docker compose ps lights` for health, or run the probe inside the
   container. The endpoint is reachable only from core on the internal
   `core-lights` network.
4. Send two operations ("turn the desk light on", then "set it to blue") and
   confirm `docker top lights` shows the same process before and after. Unplug
   or move the controller out of range, send one command, then bring it back
   and send another: the same process reconnects once and reports success or
   the controller's own failure, without restarting the container.
5. The physical result is unverified by design; the tools report "command
   sent", never a state read.

#### ntfy: native platform

ntfy is a Hermes platform plugin bundled in the pinned image, not an MCP
server. Set a topic to enable delivery. For a private subscriber, use
an ntfy server or account with access control and a server-issued token.

1. Pick a topic containing letters, digits, `-` or `_`. Set
   `CLANKA_NTFY_ENABLED=true`, `CLANKA_NTFY_TOPIC`, and the server URL if it is
   not `https://ntfy.sh`. Add `CLANKA_NTFY_TOKEN` only when the server issued
   one (reserved topics or a self-hosted server with access control).
2. On the phone, add the same server URL and subscribe to the same topic. That
   is the whole subscriber step: the app never needs the Hermes API key.
3. For outbound-only notifications, set `CLANKA_NTFY_PUBLISH_TOPIC` to the same
   topic (or another one) and leave the allowed list empty. For two-way chat,
   add the topic to `CLANKA_NTFY_ALLOWED_USERS` as well.
4. Cron jobs deliver with `deliver: ntfy`; `CLANKA_NTFY_HOME_CHANNEL` is the
   default destination. A one-shot test that does not contact a real recipient
   is the local fixture in
   [evidence/t04-hermes-integrations.md](evidence/t04-hermes-integrations.md).

#### Verification commands

```sh
# Check Compose policy, the durable settings, and the resident bridge.
bash scripts/check-compose.sh
python3 -m unittest discover -s core/tests -p 'test_*.py'
python3 -m unittest discover -s mcp/lights/tests -p 'test_*.py'
go -C voice test -race ./...
# Docker required; builds the real core and lights images.
make t04-test
```

### Hermes access and isolation (T-05)

The core is the one container with terminal and file toolsets, so its Compose
boundary is the sandbox. `scripts/check-compose.sh` enforces the static
source-level rules (including rejecting YAML merge keys, `extends`, quoted/list
env bypasses and core volume driver overrides), and pairs with
`docker compose config` and `make t05-test` for resolved/runtime verification:

| Boundary | Enforced policy |
| --- | --- |
| Mounts | Exactly `hermes-home:/opt/data` and `hermes-workspace:/workspace`; no host bind, Docker socket, BlueZ bus, Pulse socket, device or `volumes_from` |
| Host publications | Only `127.0.0.1:8642` (API) and `127.0.0.1:9120` (Webapp); a bare or `0.0.0.0` port fails |
| Networks | `core-egress` plus internal `core-search`, `core-extract`, `core-voice`, `core-lights`; `default` and every other network fail |
| Privileges | uid/gid `10000:10000`, `cap_drop: ALL`, `no-new-privileges`, `pids_limit: 256`, read-only root, `init` |
| Credentials | The core's own API, Webapp, provider and opt-in integration names only; another service may not carry a core-only key, and the Soloist key stays with Soloist |

The black-box policy suite is `bash scripts/tests/check_compose_test.sh`. It
rejects a host bind or extra core volume, a BlueZ or Pulse mount, a non-loopback
publication, host networking, an extra core network, a foreign provider key,
a Webapp file root outside `/workspace`, a missing Webapp sign-in key, and a
core credential copied onto another service. `bash scripts/check-compose.sh`
must still report every service.

Inspect the effective values without printing secrets, then run the disposable
pinned-runtime fixture:

```sh
# Schema and interpolation first.
docker compose config -q

# The runtime fixture uses the real Compose file with a fresh project,
# synthetic credentials, random loopback ports and no Pi or tailnet.
make t05-test

# Fast static policy/config checks, no Docker.
python3 -m unittest discover -s scripts/tests -p 'test_t05_access.py' -v
```

The fixture starts the pinned core, inspects the resolved container (mounts,
networks, port bindings, capabilities, read-only root, uid), checks API
`401`/`200` and Webapp sign-in separately, confirms the API bearer is absent
from the page and does not bypass sign-in, checks the durable `.env` mode
(`0600`) and key set, checks the provider/search pins, and proves the core
cannot reach a service on an unrelated private network. It never touches the
Pi, the tailnet or a real integration.

#### Tailnet owner and denial validation

The Webapp remains the working stock HTTPS surface from T-03 staging:

```sh
# Webapp only; voice uses internal core-voice and local checks use loopback.
tailscale serve --bg --https=8443 http://127.0.0.1:9120
tailscale serve status
tailscale funnel status   # must show no funnel route
```

If an external `/v1` client needs the API, add a **separate** route on 8444 to
`127.0.0.1:8642`; keep the bearer. The voice bridge uses the internal
`core-voice` network (`http://core:8642`), and local host probes use loopback
`127.0.0.1:8642`, never the Serve route. The Webapp sign-in and API bearer
are independent: Webapp credentials get `401` from `/v1/models`, and an API
bearer does not render an authenticated Webapp session.

Merge `deploy/tailscale/hermes-core.hujson` into the live policy, replace its
placeholders, and run the admin editor's tests against the complete policy.
The fragment grants `tcp:8443` and `tcp:8444` to the owner and asserts a
non-owner denial on both. Tailscale policies are additive: audit `grants` and
legacy `acls` for a surviving broad allow. Never use `tailscale funnel` for
either port. Prove the denial from a non-owner identity or tagged device, and
from the LAN (`http://<pi-lan-ip>:9120/` and `:8642` must fail; `ss -ltn` on the
Pi must show only `127.0.0.1`). Full steps and evidence format:
[hermes-access.md](runbooks/hermes-access.md).

#### Preserve the T-03 Webapp behavior

The checker requires the three `HERMES_DASHBOARD_BASIC_AUTH_*` mappings, a
`CLANKA_CORE_WEBAPP_PUBLIC_URL` mapping and
`HERMES_DASHBOARD_FILES_ROOT=/workspace`. Keep
`CLANKA_CORE_WEBAPP_PUBLIC_URL` set to the exact `https://...:8443` origin so
the WebSocket ticket and origin match, and keep the Files panel rooted at the
workspace so the durable home (sessions, memory, `.env`) stays outside it. The
T-03 evidence records both behaviors; do not "simplify" either mapping away.

#### Credentials

The private backup and restore procedure is
[hermes-credentials.md](runbooks/hermes-credentials.md). It covers the host
`.env`, the durable `$HERMES_HOME/.env`, Spotify `auth.json`, the separate
Soloist key, encrypted backup, ownership-safe restore, and rotation. The core
container never inherits the legacy Compose env vars (`GITHUB_TOKEN`,
`NTFY_TOKEN`, `SPOTIFY_CLIENT_ID`, or `OPENROUTER_API_KEY`) from the host
`.env`; the `CLANKA_*` opt-ins are the only Compose input path, and
`core/provision.py` writes the core-scoped durable keys (including `NTFY_TOKEN`
when `CLANKA_NTFY_ENABLED` is enabled with `CLANKA_NTFY_TOPIC` and a non-empty
`CLANKA_NTFY_TOKEN`) into `$HERMES_HOME/.env`.

### Hermes cutover preparation (T-06 Stage A)

Stage A replaces the operator workflows that depended on the legacy Dashboard
without deleting the legacy stack. The live Pi cutover, hands-on audio checks,
tailnet ACL changes and legacy deletion remain gated for T-06b.

#### Post-deploy smoke

`make smoke` (or `scripts/smoke.sh`) checks the loopback core:

- `CLANKA_CORE_API_KEY` is required. A missing or empty key fails non-zero; a
  missing legacy `ASSISTANT_DASHBOARD_OWNER` never skips the check.
- It reads `CLANKA_CORE_API_PORT` (default 8642), `CLANKA_CORE_WEBAPP_PORT`
  (default 9120) and the Webapp auth triad from the environment or
  `SMOKE_ENV_FILE` (`$ROOT/.env`). The env file is parsed like Docker Compose:
  single/double quotes, inline `#` comments, `export`, and `${VAR}`/`$VAR`
  interpolation against earlier keys and the process environment.
- `GET /health` must return 200. `GET /v1/models` without a bearer must return
  401; with the bearer it must return 200 and a non-empty `data` list. The
  bearer is passed through a mode-0600 header file and is never printed.
- When the Webapp triad is configured, or `SMOKE_REQUIRE_WEBAPP=1` demands it,
  `GET /api/status` must return 200 with `auth_required == true` and `"basic"`
  in `auth_providers`.
- `SMOKE_TIMEOUT`, `SMOKE_CORE_URL` and `SMOKE_WEBAPP_URL` tune the probe.

#### Voice busy deferral

The T-02 voice bridge serves a separate `GET /busy` endpoint returning
`{"busy": bool, "reasons": [...]}`. Reasons come from live state: `speaking`
(speaker floor), `listening` (microphone capture), `reply` (a voice reply turn
in flight) and `music` (a matched Pulse stream, probed with a short timeout).
Set `VOICE_BUSY_ADDR` (`127.0.0.1:${CLANKA_VOICE_BUSY_PORT:-8789}` in Compose)
to enable it; empty disables it.

Because both voice networks (`voice-models`, `core-voice`) are `internal: true`,
`voice` publishes zero host ports. `scripts/deploy-watch.sh` queries the running
container's loopback `/busy` listener via `docker exec`, `/mcp` stays private on
`:8788` over `core-voice`, and `scripts/check-compose.sh` rejects any host
`ports:` entry on `voice` or any non-loopback `VOICE_BUSY_ADDR`.

When `DEPLOY_WATCH_BUSY_URL` is unset, `scripts/deploy-watch.sh` probes a
running `voice` container's loopback `/busy` endpoint via `docker exec` first
and falls back to the legacy assistant (`ASSISTANT_HTTP_PORT`, default 8080)
only when no running `voice` container answers. Both ports are read from the
process environment, or from `$ROOT/.env` when unset there, so the watcher
uses the same ports Compose does. An explicitly empty `DEPLOY_WATCH_BUSY_URL`
disables the wait, and an explicit URL still overrides both. Past
`DEPLOY_WATCH_MAX_DEFER` minutes the deploy proceeds with a warning.

#### Backup and restore

```sh
make backup                                   # hermes-home, mode 0600
make backup INCLUDE_LEGACY=1                  # plus the three legacy volumes
AGE_RECIPIENT=age1... make backup             # encrypted .tar.gz.age
scripts/backup.sh --restore <archive> --volume hermes-home
```

The script resolves the Compose project (or takes `--project`), holds the same
deploy flock as `scripts/deploy.sh`, stops `core` around the snapshot unless
`--no-stop` is passed, mounts the source volume read-only, verifies the archive
lists cleanly, and restarts `core`. A backup refuses when any container on the
host, including one from another Compose project, holds a read-write mount of
the target volume (even with `--no-stop`); a read-only reader such as Pocket
TTS on `assistant-voices:ro` is allowed. A restore refuses while `core` runs
and while any host container still mounts the volume, read-only included.

The restore swap is atomic. The archive is extracted into a unique staging
directory beside `/data`, every existing entry is parked in a unique sibling
directory, and the staged tree is moved in; if extraction, ownership or either
move phase fails, the parked originals are moved back before the container
exits non-zero. A leftover `.clanka-prev.*` directory from an interrupted
restore fails a retry closed instead of being deleted, so the parked originals
stay recoverable. A successful restore replaces the whole volume, so stale
files that were not in the archive are removed. Ownership follows the volume
generation: Hermes volumes are `10000:10000` with `/data/.env` mode 0600, while
legacy `assistant-data`, `assistant-voices` and `assistant-samples` volumes use
`ASSISTANT_UID:ASSISTANT_GID` (default `1000:1000`, read from the environment
or `$ROOT/.env`) and keep `/data/assistant.db` mode 0600. Legacy volumes are
optional read-only backup inputs and are never mutated by a backup.

#### Disposable rehearsal

`make t06-rehearsal` runs `scripts/tests/t06_rehearsal_test.sh` with a fresh
Compose project, synthetic credentials and random loopback ports. It proves:

1. the real core passes `scripts/smoke.sh`, and fails with a bad key, a missing
   key or a stopped container;
2. `scripts/backup.sh` snapshots a marker and the durable `.env`, the volume is
   wiped, restore brings both back with mode `0600` / `10000:10000`, and smoke
   still passes;
3. legacy volumes are readable through a read-only mount and are byte-identical
   after `--include-legacy`, and a two-revision `--no-build` rollback
   (A → B → A) keeps `hermes-home` and every legacy volume intact.

Every container, network, volume and rehearsal image is removed on exit. It
never touches the Pi, tailnet, real credentials or real volumes.

**Gated for T-06b:** the controlled Pi deploy, real microphone/speaker and
Funnel checks, live tailnet policy changes, real integrations, and deletion of
the legacy services, models, demos and ADRs 0001–0008.

### Shipping a Dashboard UI-only change



The UI and the API ship separately (ADR
[0007](adr/0007-the-ui-is-a-versioned-artifact.md)). A page fix does not need a
Go rebuild or an assistant restart:

```sh
git pull --ff-only
make web-image      # build clanka/dashboard-web:<sha>, restart only that service
docker compose ps dashboard-web
```

The assistant reaches the artifact over the internal Compose network and keeps
serving the document and assets on the Dashboard origin, so identity, Host and
CSP checks stay where they are. It caches each complete bundle before serving
its index and retains three recent builds in memory. An open page can finish
loading its assets when the artifact stops. A fresh navigation uses the
embedded UI during the outage. `X-Dashboard-UI: artifact` and
`X-Dashboard-UI-Version: <tag>` on the response say which copy a page came from.
The tag is the image tag the artifact runs: `key-<content key>` after
`deploy.sh` (it changes only when `web/` does, so the container is not
recreated on every commit), or the SHA after a bare `make web-image`. It is the
build the artifact reports about itself, so after a `--no-deps` rollback of
`dashboard-web` the header shows the old tag without restarting the assistant. To go back to the copy embedded in the running assistant:

```sh
docker compose stop dashboard-web
```

`make deploy` still builds both images from the same commit. The UI embeds the
API view version it was built against, and the assistant reports its own in
every view and in `X-Dashboard-API-Version`. If the two differ, the Dashboard
shows a version-mismatch page instead of rendering undefined fields; deploy both
from the same commit, or roll back the artifact with
`GIT_SHA=<old-sha> docker compose up -d --no-deps dashboard-web` after building
that commit's image.

The Dashboard also mounts the settings/Tool-override API under `/api/`
(`/api/settings`, `/api/tools`, `/api/secrets`) behind the same identity check.
Mutating API requests must be same-origin; the debug listener keeps its own
localhost-only mount of the same handler. The **Tools and settings** page at
`/settings` edits the same service: Tool enabled/Permission, the wording lists,
and any other setting the service exposes (including the sound and voice
settings, which appear without a page change). Wording settings
(`tools.<name>.control_phrases`, `tools.<name>.examples`,
`agent.request_prefixes`, `agent.filler`, `agent.unavailable_message`), the
model name (`agent.model`), `voice.name`, `voice.rate` and
`wakeword.threshold.<model>` are marked `live` and
apply to the next request or in the background (a voice/rate change also
re-synthesizes the cached Agent Filler; a threshold change reopens the idle
detect stream). Connection-level settings (`http.addr`, `debug.addr`,
`dashboard.addr`, `tts.addr`, `wakeword.addr`, `stt.addr`, `embed.url`,
`capture.source`, `playback.sink`) are marked `restart_required`: the override
is stored, but only the next process start reads it, and the page says so. See
the [main guide](guides/README.md) for the curl examples. The Settings page's **Wake word** section
shows the allowlist and address read-only: those are connection settings
(`WAKEWORD_MODELS`, `wakeword.addr`), so change `.env` and restart. Each
per-model threshold (`wakeword.threshold.<model>`) is live and editable there;
Reset returns to `WAKEWORD_THRESHOLD`/`WAKEWORD_THRESHOLDS` or `config.yaml`, and
a change reopens the idle detect stream so it applies to the next detection.
The Health page's Wake word rows show what the service advertises. The
optional stop model (`WAKEWORD_STOP`, #503) is shown there too; it is requested
only while a reply plays.

The **Activity** page at `/activity` lists recent requests from a bounded
in-memory ring plus the durable SQLite history fed by the same completion that
writes the structured `request` log line; older pages and searches read the
database, and retention trims old rows to a summary. It shows the chosen route, measured stage timings, Tool calls and
outcome; Response latency appears only when reply audio actually started. Its
typed box runs the normal pipeline text-only (no Pi speech), including a pending
Confirmation answered with `yes`/`no`, and shows the reply in the page. Local-only
Tool results are visible on this authenticated page and nowhere else: the ring
is not persisted and is never part of a model prompt, Notification or the public
health listener.

The **Voices** page at `/voices` lists built-in and custom Pocket TTS states,
uploads a `.safetensors` state (at most 32 MB; `.pt`/`.pth` are refused),
previews one in the browser, chooses the active voice and speech rate, and
records an optional source/consent note. An upload is staged and header-checked
before TTS is called, then smoke-tested and published atomically; a rejected
file leaves the library unchanged. Previews synthesize one short phrase to WAV
and never play on the Pi speaker or change the active voice. See the [main guide](guides/README.md) for
the validation and rollback sequence.

The **Personas** page at `/personas` creates, edits and selects a persistent
bundle of voice, personality prompt, Agent Filler and Unavailable wording.
Selecting applies all four settings in one transaction after validating the
voice state, so a stale or unknown voice leaves the previous voice and wording
untouched. The personality prompt reaches the Agent path only through the one
prompt builder's labelled system part. The active voice and the active
Persona's voice both warm-load at startup; a stale Persona voice is skipped and
reported, while the speaking voice keeps #63's single fallback Announcement.
Creating or editing a Persona makes no model call, and the page needs no TTS
service to list or edit the library. See the [main guide](guides/README.md) for the spoken examples.

The **Secrets** page at `/secrets` lists every declared secret (Tool modules
and the active Agent provider) with `set`, `last4`, update time and source
(`.env` or stored). Replace and Clear post to the same authenticated Dashboard;
a cleared stored value falls back to `.env` immediately. No value is revealed,
prefilled or echoed, and a new module declaration appears without a page edit.

GitHub uses two secrets there: `GITHUB_TOKEN` (fine-grained PAT, issues and pull
requests) and the optional `GITHUB_NOTIFICATIONS_TOKEN` (classic PAT, only the
`notifications` scope, used solely by `github.notifications`). Leaving the
second one unset is not an error; the Health page shows `github notifications`
as not configured and the other GitHub Tools stay healthy.

The **Scheduled alerts** page at `/alerts` lists every active Timer, Alarm and
Reminder with its next fire time, label or message and kind in the live
timezone. Cancel stops one alert by its manager id (a ringing Alarm stops only
that Ring). Each Alarm exposes its sound, volume and ramp overrides: blank keeps
the current value, `0` is an explicit value, and Default clears the field back
to `sounds.alarm_ring` / `ring.alarm.*` as NULL. The same page shows the newest
missed alerts from the shared local history, including a fired row with no
pending schedule. Retention purges alert history older than `alerts.history_days`
(default 90) and caps the table to `alerts.history_rows` (default 1000) newest
rows once at startup, keeping the newest row per kind. Every write needs the
Dashboard identity and a same-origin request; the forms work without JavaScript.

Notifications use the public ntfy.sh by default (`notify.url`). The ntfy topic
is generated once into that secrets table on first use, so it is never in
`config.yaml`; to connect a phone without reading the database, set
`NTFY_TOPIC` in `.env` before first use and subscribe the ntfy app to it. A
self-hosted ntfy with access control needs a server-issued token in
`NTFY_TOKEN`; a random local token is not accepted, and the assistant never
invents one. Outbound HTTPS to the configured ntfy server must be reachable
from the Pi. See **Notifications** in the [main guide](guides/README.md) for
the security
caveat and the self-hosted token steps.

The Health page shows the seven legacy services it checks (`embed`,
`assistant`, `wakeword`, `stt`, `tts`, `web-search`, `soloist`), the resolved location,
each Tool module that declares a health check, and the two Spotify grants
separately. `embed` and `web-search` are checked over HTTP `/healthz`; the wakeword
Compose row performs a fresh `describe` of the service each refresh (the row
reports the probe's measured round trip, not a cached hit) and the page's
model rows reuse that result, while `stt` and `tts` are checked with
`describe`; `assistant` is the process serving the page; `soloist` is checked
by the heartbeat it writes to the metadata-only status directory, and an
expired build is a failure. One refresh is bounded by
`dashboard.health_timeout` (3 s), and checks that overrun are shown as timed
out. These are endpoint/status checks, not Docker's container health field.

### Audio and the Echo Dot

During the Hermes migration, use the [voice staging procedure](voice.md) to
move the microphone and speaker from the legacy assistant to the voice bridge
and back within the deployed Compose project.

- [ ] Install the host audio stack (PipeWire with its PulseAudio-compatible
      socket, plus Bluetooth support). Package names differ between Pi OS
      releases; confirm `pactl info` talks to a running server before pairing.
- [ ] Install the equalizer's LADSPA plugin on the host, not in a container
      (ADR-0008): `sudo apt install caps`. The Assistant loads it through the
      audio server, so a container image cannot supply it. Without it the
      Dashboard Health page shows `Equalizer` as an error with
      `Failure: No such entity` and playback stays flat. Verify with
      `ls /usr/lib/ladspa/caps.so`; see [audio/equalizer.md](audio/equalizer.md).
- [ ] Pair and trust the Echo Dot:

      ```sh
      bluetoothctl
      power on
      agent on
      default-agent
      scan on
      pair <MAC>
      trust <MAC>
      connect <MAC>
      ```

- [ ] Keep the Echo Dot connected and stop it re-announcing. The Echo says
      "Playing from <Pi name>" every time the A2DP stream reopens, and
      WirePlumber closes an idle Bluetooth output after about 5 s by default,
      so without this every reply after a pause triggers the announcement.
      Check the version with `wireplumber --version`. On 0.4 (current Pi OS),
      write `~/.config/wireplumber/bluetooth.lua.d/99-clanka-echo.lua`,
      replacing `<MAC_>` with the MAC in underscore form
      (`AA_BB_CC_DD_EE_FF`):

      ```lua
      bluez_monitor.properties["with-logind"] = false  -- headless: no seat
      table.insert(bluez_monitor.rules, {
        matches = { { { "device.name", "equals", "bluez_card.<MAC_>" } } },
        apply_properties = {
          ["bluez5.auto-connect"] = "[ a2dp_sink ]",
          ["device.profile"] = "a2dp-sink",
        },
      })
      -- Never suspend the Echo's output, so the stream stays open.
      table.insert(bluez_monitor.rules, {
        matches = { { { "node.name", "matches", "bluez_output.<MAC_>.*" } } },
        apply_properties = { ["session.suspend-timeout-seconds"] = 0 },
      })
      ```

      0.4 reads only these Lua files and ignores `wireplumber.conf.d/*.conf`
      (0.5 syntax). On 0.5, put the same settings in
      `wireplumber.conf.d/` as `monitor.bluez.rules` instead. Run
      `systemctl --user restart wireplumber`; if the Echo does not reconnect,
      run `bluetoothctl connect <MAC>`. To verify, play a sound and wait 10 s:
      `pactl list short sinks` should show the bluez output as `IDLE`, not
      `SUSPENDED`. Over SSH, `export XDG_RUNTIME_DIR=/run/user/$(id -u)` first.
      A real disconnect (reboot, Echo restart) still announces; the Echo has no
      setting to turn that off.
- [ ] Make the Echo Dot the default sink and check playback:
      `pactl set-default-sink <sink>`; `speaker-test -t wav -c 2`.
- [ ] Compose mounts the host's Pulse socket into `assistant` and `soloist`
      only (#17, ADR-0004); set `ASSISTANT_UID`/`ASSISTANT_GID` to the user
      that owns it and `ASSISTANT_PULSE_SINK` to the Echo Dot's sink. Soloist
      uses the Pulse default sink, so keep the Echo Dot as the host default (or
      set `SPOTIFY_PIPEWIRE_DEVICE` to its native PipeWire node). Never give
      the socket to the ML services.

### Spotify Connect and Web API

Spotify is optional. Pairing and Web API auth are separate; one can work
without the other.

- [ ] Create an app in the Spotify Developer Dashboard and add the exact
      redirect URI to its **Redirect URIs** allowlist:

      ```text
      https://<pi-name>.<tailnet>.ts.net/spotify/callback
      ```

      HTTPS is required except for a loopback IP literal; `localhost` is not
      accepted. Development mode is fine for one account: its owner needs
      Premium and it allows five authenticated users. There is no client
      secret; the flow uses Authorization Code with PKCE.
- [ ] Put the public client ID and the same redirect URI in `.env`:
      `SPOTIFY_CLIENT_ID`, `SPOTIFY_REDIRECT_URI`, and optionally
      `SPOTIFY_DEVICE_NAME`, `SPOTIFY_MDNS_HOSTNAME`,
      `SPOTIFY_INITIAL_VOLUME`, `SPOTIFY_CACHE_MB`, `SPOTIFY_WS_ADDR`,
      `SPOTIFY_STREAM_MATCH` and `SPOTIFY_PIPEWIRE_DEVICE`. A client ID
      without a redirect URI (or the reverse) is a startup error, not a
      silently disabled button.
- [ ] Provide the Soloist API key and binary. The official archive is
      proprietary and is not committed or baked into an image. Get a key from
      <https://developer.spotify.com/documentation/soloist>, then either put it
      at `~/.cache/clanka/soloist/api-key` (mode 0600) or import it once with
      `SOLOIST_API_KEY_FILE=/path/to/key scripts/soloist-setup.sh`. The script
      downloads the archive for this host's architecture; `make soloist-update`
      refreshes it before the build expires. `scripts/deploy.sh` runs the setup
      automatically when an API key is configured (otherwise the `soloist`
      service is skipped via the `spotify` profile).
- [ ] `soloist` uses **host networking**. Spotify Connect discovery is mDNS; a
      Docker bridge network hides the multicast from the LAN. No port is
      published. Allow UDP 5353 on the LAN. Soloist advertises the device
      itself, so the host needs no Avahi daemon or D-Bus socket mount.
      `SPOTIFY_MDNS_HOSTNAME` sets the container's hostname, kept distinct from
      the Pi's own `.local` name.
- [ ] Pair once: open Spotify on a phone or desktop on the same LAN, play
      something, open **Devices**, and choose `Clanka` (or
      `SPOTIFY_DEVICE_NAME`). The credentials are cached in Soloist's private
      `~/.cache/clanka/soloist/data` directory; later container restarts and
      image updates reuse them. The Assistant never mounts that directory.
- [ ] Open the Dashboard's `/spotify` page over Tailscale and click **Connect
      Web API**. The callback writes only `SPOTIFY_REFRESH_TOKEN` to the
      write-only secrets table. The same token appears on `/secrets`; the
      Spotify page never shows it.
- [ ] Check `/health`: **Connect pairing** reports paired/not paired (or
      unavailable when the heartbeat is stale), and **Web API auth** reports
      connected/configured/reconnect needed separately. A missing or stale
      Soloist heartbeat is never guessed as paired, and an expired build is an
      error with the update command. Development-mode refresh tokens last six
      months; a **reconnect needed** state means Connect again.
- [ ] Playback (#72, code-complete, live acceptance pending): after pairing and
      Web API connect, say "play Radiohead"; the Tools target only the Connect
      device named `SPOTIFY_DEVICE_NAME` (`Clanka`). Check that "skip", "pause"
      and "next" advance the track and "resume" resumes it, that music dips during a reply, a
      Timer Ring and after the wake word, and that "what's playing" answers.
      Ducking uses `pactl` against Soloist's `spotify` Pulse sink input, so it
      needs the same Pulse socket the Assistant already mounts.
- [ ] Playlists (#73, code-complete, live acceptance pending): after Web API
      connect, say "play my <one of your playlists> playlist on shuffle". The
      assistant loads your playlists in the background at startup and every 6
      hours, so a playlist made minutes ago is not found until the next refresh
      or a restart. Also try "shuffle the music", "repeat this song", "go back a
      song", "add <song> to the queue" and "like this song". An existing Web
      API grant already has the needed scopes (`playlist-read-private`,
      `user-library-modify`, `user-modify-playback-state`) if it was made with
      the #71 scope list; otherwise click **Connect Web API** again. None of
      this has run against a real account.
- [ ] `music.max_volume` (Dashboard Settings) is unset, meaning no cap, until the
      #70 spike gives a value. Set it there once measured; it caps
      `spotify.volume`, a level passed to `spotify.play`, and a louder device at
      play start.
- [ ] Troubleshoot with `docker compose logs soloist` and `docker compose ps`.
      The `~/.cache/clanka/soloist/status` directory is metadata only; `data/`
      and `api-key` hold credentials and must be treated like the secrets
      database.

### The stack

- [ ] Clone the repo: `git clone https://github.com/Jairik/clanka-bot ~/clanka-bot`
- [ ] Create the host-local `.env` and adjust it:
      `cd ~/clanka-bot && cp .env.example .env`, set `TZ`, ports,
      `ASSISTANT_PULSE_SINK` and `ASSISTANT_PULSE_SOURCE` (the `parec` source
      from `pactl list short sources`), and set `ASSISTANT_DASHBOARD_OWNER` to
      your Tailscale login if you want the Dashboard (empty disables it).
      `.env` is gitignored and never baked into an image.
- [ ] `make check`
- [ ] `make deploy` (or `scripts/deploy.sh`)
- [ ] Verify: `docker compose ps`, `curl -s localhost:8080/healthz`
- [ ] The `assistant-data` volume holds the SQLite database (ADR-0003) and the
      `sounds/` sound library (canonical WAVs uploaded or dropped there). It
      survives container restarts and image rebuilds. `assistant` is its only
      mounter. It holds settings overrides and unencrypted secrets (API keys,
      tokens) in a file mode 0600; treat a backup like the secrets it contains.
- [ ] Back up the Hermes core's durable volume. `make backup` runs
      `scripts/backup.sh`: it stops `core` for a consistent snapshot, writes a
      `backups/hermes-home-<UTC>.tar.gz` archive with mode 0600, verifies that
      it lists cleanly, and starts `core` again. `--include-legacy` (or
      `make backup INCLUDE_LEGACY=1`) also snapshots the existing
      `assistant-data`, `assistant-voices` and `assistant-samples` volumes
      read-only; legacy volumes are never mutated or deleted. Set
      `AGE_RECIPIENT=age1...` to write a `.tar.gz.age` archive instead. Restore
      with `scripts/backup.sh --restore <archive> --volume hermes-home` while
      `core` is stopped; extraction is chowned to `10000:10000` and
      `/data/.env` is forced to mode 0600. The archive contains the durable
      `.env`, so treat it like the secrets it holds. The legacy database and
      wake recordings stay in their own volumes for rollback and are not
      imported. To restore one of them, stop `assistant` and run
      `scripts/backup.sh --restore <archive> --volume assistant-data` (legacy
      volumes use `ASSISTANT_UID:ASSISTANT_GID`, default `1000:1000`), then
      start it and check the migration log in `docker compose logs assistant`
      for a clean startup.
- [ ] The `web-search` (SearXNG) service is internal-only: Compose publishes no
      host port for it, runs no valkey and keeps no data volume. It reads
      `searxng/config/settings.yml` (JSON output, limiter off, three engines,
      1.5 s engine timeout) and is pinned to the official 2026.11.12 image. Set
      `SEARXNG_SECRET` in `.env` only if the host rotates internal application
      secrets; the default is a non-authenticating internal value. Troubleshoot
      with `docker compose logs web-search` and
      `docker compose exec web-search wget -qO- http://127.0.0.1:8080/healthz`.
      See `searxng/README.md` for the pinned image and the settings rationale.
- [ ] Firecrawl (`firecrawl-api`, `-playwright`, `-redis`, `-rabbitmq`,
      `-postgres`) backs `web_extract` only (ADR-0010). Compose publishes no
      host port: core reaches the API on the internal `core-extract` link, the
      queue/database stay on `extract-backend`, and only the API and Playwright
      join `extract-egress` for page fetches. `core` does not `depends_on` any
      Firecrawl service, so an unhealthy extract stack never blocks startup or
      voice. Set `FIRECRAWL_POSTGRES_PASSWORD` to 32+ random characters in the
      private `.env` (`openssl rand -hex 32`); without it Compose falls back to
      a non-secret internal value that is fine for local runs but not for the
      Pi. The API image is pinned to release `v2.11.162`; Playwright and
      NUQ-Postgres have no release tags upstream and are pinned by their newest
      multi-arch sha tag and digest in `firecrawl/Dockerfile.*`. Troubleshoot
      with `docker compose logs firecrawl-api` and
      `docker compose exec firecrawl-api curl -fsS http://127.0.0.1:3002/`.
      Budget about 5 GiB of container memory limits (3 GiB for the API's five
      Node processes, 1 GiB for Playwright); a 4 GB Pi is too small once the
      rest of the stack runs. The bare Pi install publishes the API as
      `127.0.0.1:3002` in the local `docker-compose.override.yml` and sets
      `FIRECRAWL_API_URL` in `HERMES_HOME/.env`.
- [ ] `web.fetch` makes direct public HTTP(S) connections from `assistant`:
      it ignores `HTTP_PROXY`/`HTTPS_PROXY`, refuses loopback, private,
      link-local, CGNAT/tailnet and special-purpose addresses before dialling,
      pins the validated DNS answer and revalidates every redirect. Do not put
      a transparent proxy in front of the container; that would bypass the
      dial-time address policy. The Tool reads at most
      `tools.web.fetch.max_bytes` (2 MiB) and returns at most
      `tools.web.fetch.max_chars` (4000) runes of readable text. It also
      opens only a URL the user named or a `web.search` returned in the last
      30 minutes (`tools.web.fetch.require_provenance`, default true); leave
      that switch on so a prompt-injected page cannot invent an egress address.
- [ ] The separate `assistant-voices` volume holds custom voice states at
      `/app/data/voices` in `assistant`; `tts` mounts only that volume,
      read-only, at `/voices`. Only the voices subtree is exposed, never the
      database or secrets. Back it up with `assistant-data`.
      `docker compose down -v` deletes both: back them up first if the
      settings, sounds, voices or secrets matter.
- [ ] Personal wake-phrase samples recorded on the Dashboard's
      `/voice-samples` page live in the separate `assistant-samples` volume at
      `/app/data/wake-samples`, not on `assistant-data`, so a database backup
      does not take the owner's voice with it. Finished `.tar.gz` bundles are
      written to `/exports`, bind-mounted from `./exports` in the checkout
      (`scripts/deploy.sh` creates it with the deploy user's ownership). They contain the owner's
      voice: they are gitignored, never uploaded, never logged, and are not
      part of a backup that leaves the host. To copy one to the desktop, set
      `ASSISTANT_VOICE_SAMPLES_HOST_DIR=/home/rbpi/clanka-bot/exports`,
      `ASSISTANT_EXPORT_SSH_USER=rbpi`, `ASSISTANT_EXPORT_SSH_HOST=pi` and
      optionally `ASSISTANT_EXPORT_DESKTOP=<desktop>` in `.env`; leave them
      empty to hide the copy lines and use Download. Then run
      `wakeword/train import rbpi@pi:/home/rbpi/clanka-bot/exports/<bundle>
      .` on the desktop. `docker compose down -v` deletes the takes; copy the
      bundles off first.
- [ ] `~/.cache/clanka/soloist/data` holds Spotify Connect credentials, the
      device identity and settings; `cache/` holds audio; `api-key` holds the
      Soloist key. Only `soloist` mounts them. `status/` holds a metadata-only
      heartbeat (pairing/session/device/expiry/timestamp) and is mounted
      read-only into `assistant` at `/spotify-status`; it contains no
      credentials. Removing the private directory means pairing again.
- [ ] Custom voices: upload pre-exported Pocket TTS `.safetensors` states on
      the Dashboard's `/voices` page, or copy them into the voices volume for
      example `docker compose cp ./jarvis.safetensors
      assistant:/app/data/voices/` and restart `assistant`. Only
      `.safetensors` is accepted, at most 32 MB; `.pt`/`.pth` pickle files are
      refused. The Dashboard path stages the file, runs the header check before
      any model call, smoke-tests it, records the revision it passed against,
      and publishes it atomically; it also flags a stale state for re-export and
      records the optional consent note. A manual copy is picked up by a
      restart, which runs the same checks during the library rescan. The active
      voice warm-loads; others load on first use.
- [ ] Reboot once and confirm the stack comes back without a login.

## Image tags and rollback

Every service is tagged `clanka/<service>:<short SHA>`. A deploy builds the
current SHA; a rollback checks out an older commit and reuses the images built
for it, so the matching model weights come back too. The rollback path runs the
historical `clanka/<service>:<sha>` images directly: it clears every
`CLANKA_TAG_*` variable and never creates or retags a content-key image, so a
rollback cannot silently run (or overwrite) another commit's key tag. Nothing
pulls over the internet at deploy time except base images that Docker has not
cached yet.

## Image retention and disk space

Every deploy builds a complete set tagged `clanka/<service>:<short SHA>`, so
the earlier sets stay tagged and consume the SD card or SSD. Plain
`docker image prune` removes only *dangling* images and reclaims nothing here;
`docker image prune -a` would delete the older tags that rollback needs, so do
not use it (or `docker system prune`) on this host.

`scripts/deploy.sh` prunes after a successful health wait, best effort: a prune
problem warns and the deployment still succeeds. `make prune-images` runs the
same pass by hand. The policy is deliberately narrow:

- Only `clanka/*` tags matching a commit SHA (`^[0-9a-f]{7,40}$`) are
  candidates. `dev`, `arm64-*` and other local tags are never touched.
- `clanka/*:key-<key>` tags (what Compose runs) follow the SHA sets: after the
  SHA pass, a key tag whose image no surviving SHA tag and no running container
  uses is removed. An unchanged service's image is shared by many commits' SHA
  tags, so it stays as long as any kept commit names it.
- The deployed SHA (`GIT_SHA`), the newest `DEPLOY_KEEP_IMAGES` **commits**
  (default `3`) and any `DEPLOY_PINNED_SHAS` survive. The window counts distinct
  commits, not tags: a deploy that leaves a commit tagged several ways (a 7-char
  deploy tag plus its 12- or 40-char spellings, or a short tag left by a partial
  build) collapses into one slot, so every tag of a kept commit survives and
  older, distinct rollback sets are not evicted. A rolled-back-to SHA is the
  deployed SHA, so it stays; commits newer than it are kept by the newest-N
  rule. A commit that has tags only for some services (a partial build) still
  counts once, because it is the smallest possible rollback handle.
- A set with a tag used by a running container is kept whole. A failed
  `docker image rmi` warns and continues.
- If the image list or the running-container list cannot be read, or the
  deployed SHA has no tags, nothing is removed and the script exits non-zero.
  `deploy.sh` turns that into a warning.
- Every removed tag is printed, with `docker system df` before and after.

```sh
make prune-images
DEPLOY_KEEP_IMAGES=5 make prune-images
DEPLOY_PINNED_SHAS=<sha>,<sha> make prune-images
docker image ls --filter reference='clanka/*'       # inspect the inventory
docker image rmi clanka/assistant:<old-sha>         # one old tag, if you must
```

The BuildKit cache is separate and host-wide: Docker cannot scope it to one
Compose project. A plain deploy does not prune it, because a cache prune can
slow the next build or make it re-download a weights layer. To bound it
deliberately (including during a deploy):

```sh
DEPLOY_PRUNE_BUILD_CACHE=1 make prune-images
DEPLOY_PRUNE_BUILD_CACHE=1 DEPLOY_BUILD_CACHE_AGE=72h make prune-images
```

That opt-in runs `docker builder prune -f --filter until=168h` (or the
configured age) and, like the image prune, only warns on failure. Check
`docker system df` after a few deploys; the old image sets shrink without
touching the running stack.

## Model weights layer

Every service is built locally from its build context, even when it wraps an
upstream image (the official openWakeWord image is the base of
`clanka/wakeword`, the pinned official SearXNG image is the base of
`clanka/web-search`, and the pinned Firecrawl, Redis and RabbitMQ images are
the bases of the `clanka/firecrawl-*` services, not used as separately tagged
upstream images). That is what gives every service the SHA tag that rollback
needs. `make check` also
enforces the image tag, build context, restart policy and local-only health
check.

ML images (`wakeword`, `stt`, `tts`, `embed`) must download or copy model
weights in an early layer **before any `COPY` of application code**, so editing
Go/Python code reuses the weights layer instead of re-downloading a model.
Dependency manifests (`requirements.txt`, `pyproject.toml`, `go.mod`, …) and the
fetch script itself (`prefetch.py`) may be copied before the weights layer.
`wakeword` copies its trained `models/clanker.tflite` in that early layer, before
the `healthcheck.py` COPY.

`scripts/check-compose.sh` (run by `make check`) parses each locally built ML
Dockerfile and fails when a detected weights download comes after the first
code `COPY`; it warns when it cannot detect a weights layer at all. It
recognises `snapshot_download`, `hf_hub_download`, `from_pretrained`,
`SentenceTransformer(...)`, `RUN python prefetch.py`, `/models` and the
download CLIs.

The six-service baseline remains as verified in #66. `make check` reports OK
for the current service set. The Soloist runtime image builds locally for this
host and carries only shared libraries, because the proprietary binary is
downloaded by `scripts/soloist-setup.sh` and mounted read-only at deploy time.
It needs host networking and the host Pulse socket, so it is not run under
`--network none`. `dashboard-web` is the static Dashboard artifact: it serves
files only and the assistant embeds the same build, so it runs healthy with
`--network none`. `core` wraps the digest-pinned Hermes image and is a normal
hardened service with no exception.
The ML images still start healthy with `--network none`. A
code-only `stt` rebuild logs `RUN python prefetch.py` as **CACHED** and rebuilds
only the app-code `COPY`; the same holds for `tts` (prefetch layer cached) and
`embed` (`SentenceTransformer(...)` layer cached), and `wakeword` keeps its
`models/clanker.tflite` layer cached and reruns only its `healthcheck.py`
`COPY`.
`web-search` wraps the pinned upstream SearXNG image and carries no weights
layer of its own.

## Container privileges and the system D-Bus grant

`assistant`, `embed`, `wakeword`, `stt`, `tts`, `web-search`, `firecrawl-api`,
`firecrawl-playwright` and `firecrawl-redis` run with
`no-new-privileges:true`, `cap_drop: [ALL]` and `pids_limit: 256`.
`firecrawl-rabbitmq` and `firecrawl-postgres` start as root to chown their data
directory and then drop privileges, so they set `no-new-privileges` and
`pids_limit` but not `cap_drop: ALL`. None of them
binds a privileged port, mounts a device, or needs a setuid helper, so Docker's
default capability set buys nothing. `scripts/check-compose.sh` (run by
`make check`) enforces the exact block rather than the presence of a word: it
rejects a missing or duplicate `security_opt`/`cap_drop`/`pids_limit`, any
`cap_add` or `privileged: true` that would re-add capabilities, a
`security_opt` that is not exactly `no-new-privileges:true`, a `cap_drop` that
is not exactly `ALL`, and a `pids_limit` other than 256. Docker treats 0 and -1
as unlimited, so the checker requires the documented value. It also fails any
service in none of its three classification lists, so a new service has to
choose a class on purpose. The checker is source-level and offline (it reads the
flat compose layout without a Docker daemon), so `docker compose config` remains
the schema and render check.

`core` carries the additional T-05 sandbox rules: exactly its two named volumes,
no host bind or host feature, loopback-only publications, the five core
networks, uid `10000:10000`, a read-only root and its own credential allowlist.
See [Hermes access and isolation](#hermes-access-and-isolation-t-05).

`soloist` is out of scope for this block in #241. Host networking is not a
Linux capability, so it is not a reason to keep capabilities; Soloist runs as
the host UID and already sets `no-new-privileges:true`, which the checker still
enforces. `dashboard-web` is the only full exception, and it cannot drop
capabilities: nginx's master starts as root, chowns `/var/cache/nginx`
(`CAP_CHOWN`) and drops its workers to uid 101 (`CAP_SETUID`/`CAP_SETGID`), so
`cap_drop: ALL` makes it exit before it serves anything. A follow-up can
evaluate `nginx-unprivileged`, which removes that need.

`pids_limit` counts tasks in the container's pids cgroup: threads and
healthcheck processes as well as the main process. 256 is deliberate headroom
measured by starting and health-checking every service under the cap; the
thread pools in use (`tts` requests four OMP threads, `stt`/`embed` use
onnxruntime/torch pools, and `web-search` runs two Granian workers) all fit.
Raise the number deliberately, with a comment and a checker update, when a
model's thread count changes, so a future `EAGAIN` on fork is not misread as a
model failure.

`read_only: true` is deliberately not set. `tts` and `embed` may write a
runtime model cache, `web-search` owns `/var/cache/searxng`, and a read-only
root that breaks one of those is worse than the hardening. Adding it per
service is a follow-up that needs a dev-box start check first.

### The system D-Bus mount

`assistant` bind-mounts the host's `/run/dbus/system_bus_socket` so the pinned
Python Bleak helper can drive BlueZ through the host `bluetoothd`
([ble-lights.md](ble-lights.md)). The staged T-04 `lights` service is the
new-stack owner of the same mount; `scripts/check-compose.sh` reserves the bus
for exactly `assistant` and `lights`, so no core, voice or model service can
widen its host access by copy-paste. The mount is **not** scoped to Bluetooth,
and `:ro` would not scope it either: a mounted AF_UNIX socket grants whatever
the host D-Bus policy allows the container's UID. That covers BlueZ (adapter
power and reset, agent registration) and can also cover systemd, logind,
NetworkManager and other system services. The assistant is the one container
that handles untrusted text, so this is its widest host interface. No path from
model output or a fetched page to arbitrary command execution or an
attacker-chosen D-Bus method was found. The only execs take typed arguments:
the BLE helper receives a saved, validated device address, a fixed protocol
characteristic and a hex payload; the `pacat`/`pactl` helpers take typed
arguments; and the `yt-dlp` query is `--`-guarded and never goes through a
shell. It stays because BLE control is a feature, not because the bus is a safe
default: do not add another bus mount to a compute service.

A narrower future option is an `xdg-dbus-proxy` or `dbus-broker` policy that
exposes only `org.bluez`. That needs a Pi-verified change and is not applied
here. Until then, keep the host bus policy as it is: do not loosen the whole
system bus to fix a BLE permission error, and give the assistant UID only its
Bluetooth group access. The final hardware check is a manual Lights write on
the Pi; the dev box cannot reproduce the host's bus policy or adapter.

## arm64 builds on the dev box (optional)

`make build-arm64` builds every image with
`DOCKER_DEFAULT_PLATFORM=linux/arm64` (Docker buildx). It needs QEMU binfmt
registered once:

```sh
docker run --privileged --rm tonistiigi/binfmt --install arm64
```

Use it as a build/smoke check only. QEMU cannot reproduce Pi 5 speed, 16K-page
breakage or Bluetooth, so latency work stays on the Pi.

## Troubleshooting
 
After every failed deploy, run `make doctor` to verify host prerequisites
(Pulse socket and cookie, Docker daemon and disk space, `.env`, permissions).
Then:

- **Deploy says the tree has local changes**: commit/stash them, or move
  scratch files out of the repo. `.env` is ignored and does not count.
- **Health wait fails**: the printed `docker compose ps` shows which service;
  its last 100 log lines follow. Increase `DEPLOY_HEALTH_TIMEOUT` only after
  checking that the service is actually starting (not crash-looping).
- **Rollback says an image is missing**: that SHA was never deployed here.
  Check it out and build it once with `git checkout <sha> && make build`, or
  deploy it without the SHA argument from a clean checkout.
- **Prune says the deployed SHA has no `clanka/*` tags**: the run had a
  different (or no) `GIT_SHA`, so nothing was removed. Check
  `docker image ls --filter reference='clanka/*'` and rerun with the right
  `GIT_SHA=... make prune-images`; `deploy.sh` only warns and keeps the stack
  running.
- **Rollback after a reboot**: containers use `restart: unless-stopped`, so a
  reboot brings back the last deployed images. To change versions, run the
  deploy script again.
