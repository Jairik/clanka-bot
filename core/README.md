# clanka core

The persistent Hermes Agent v1.0.0 that owns inference, memory, sessions, skills
and cron ([ADR-0009](../docs/adr/0009-hermes-is-the-core.md)). One gateway serves
the OpenAI-compatible API on `:8642` and the stock Webapp on `:9120`; the voice
bridge (T-02) and browser (T-03) use the same `HERMES_HOME`, so they share one
transcript and one memory.

## Pin

| Item | Value |
| --- | --- |
| Upstream tag | `nousresearch/hermes-agent:v1.0.0` |
| Multiarch index | `sha256:0e964bd756f03328d591d12e5457259fdc494f014defc800dfe36798f9d392a8` |
| `linux/arm64` manifest | `sha256:1aaef3c5926e34f102f045f3c85e8831fab3fafd7cd6efdb7016467beeb34411` |
| `linux/amd64` manifest | `sha256:f990faa486dcc365a8ac2e7751059926aab05c20780c3d13c802895a913a0eb7` |

`Dockerfile` pins the index digest, so Docker resolves the correct platform
manifest on each host. The wrapper adds the committed config, SOUL, skills and
first-boot entrypoint; it does not fork the runtime.

## Runtime shape

- **One gateway.** `gateway run --no-supervise` is the container's main process.
  The deprecated `hermes dashboard` service is not started.
- **Unprivileged.** The stock image normally starts as root for s6. The
  entrypoint runs the image's documented non-PID-1 bootstrap (`stage2-hook.sh`
  then `main-wrapper.sh`) as uid/gid 10000, so Compose can set
  `user: "10000:10000"`, `cap_drop: ALL` and `no-new-privileges`. The root-only
  chown/remap warnings in the bootstrap are expected; the named volumes are
  already hermes-owned.
- **Durable home.** `hermes-home` mounts at `/opt/data` and holds `state.db`,
  sessions, memories, skills, cron and the seeded `config.yaml`/`.env`. Never
  mount this home into a second gateway.
- **Separate workspace.** `hermes-workspace` mounts at `/workspace`. It is the
  terminal cwd and the root for the file write and patch tools.
  Reads and the terminal remain container-wide by design; the container is the
  sandbox and has no host paths, Docker socket, D-Bus or Pulse socket.
- **First boot only.** The entrypoint seeds `config.yaml`, `SOUL.md` and
  `skills/*/` when they are absent. Existing files on the durable volume win,
  so operator edits, generated skills and the agent's own changes survive an
  image replacement.
- **Speaker registration.** When `VOICE_MCP_TOKEN` is configured, the
  entrypoint adds the `voice` MCP server to a new or existing config if the
  server is absent. It stores the token in the private Hermes environment
  file. [Voice staging](../docs/voice.md)

## Auth and network

- Both host publications are loopback-only:
  `127.0.0.1:8642` (API) and `127.0.0.1:9120` (Webapp). `tailscale serve` should
  proxy the Webapp for the tailnet; the API is for the local voice bridge and
  `/v1` clients. Do not publish either port on `0.0.0.0`.
- `API_SERVER_KEY` is required even on loopback. Set `CLANKA_CORE_API_KEY` in
  the private Compose `.env`; the entrypoint writes it to `$HERMES_HOME/.env`
  (mode 0600) and removes the process copy. Empty lets the image generate a key
  on a fresh home; a request with no or a wrong key gets `401`.
- The Webapp needs `CLANKA_CORE_WEBAPP_USERNAME`, `..._PASSWORD` and a stable
  `..._SECRET`. A non-loopback `webapp.host` refuses to serve without a sign-in
  provider; the gateway and API stay up, so an unconfigured Webapp fails closed.
  Username/password is for a trusted LAN or VPN (Tailscale), not public exposure.
- The staged route uses `CLANKA_CORE_WEBAPP_PUBLIC_URL`, the exact browser URL
  (for example `https://pi.tailnet-name.ts.net:8443`). The entrypoint writes it
  to `webapp.public_url` for reverse-proxy and WebSocket origin handling.
  Access relies on the tailnet grant, stock sign-in, and WebSocket tickets.
  An empty variable leaves the durable origin in place.
  [Owner runbook](../docs/deploy.md#hermes-webapp-over-tailscale-t03-staging)
- The Webapp file browser is rooted at the tool workspace with
  `HERMES_DASHBOARD_FILES_ROOT=/workspace`. The durable home (sessions, memory,
  `.env`) sits outside the browser file boundary.
- The core has its own `core-egress` bridge for approved upstream traffic and
  separate internal `core-search`, `core-extract`, `core-voice` and
  `core-lights` networks. It shares no network with the assistant, TTS or
  Pulse.

## Access and credential boundary (T-05)

- Compose mounts only `hermes-home:/opt/data` and
  `hermes-workspace:/workspace`. The core has no host bind, Docker socket,
  BlueZ system bus, Pulse socket, device or `volumes_from`. It joins exactly
  `core-egress`, `core-search`, `core-extract`, `core-voice` and
  `core-lights`; both host publications stay on `127.0.0.1`. It runs as uid
  `10000:10000` with `cap_drop: ALL`, `no-new-privileges`, `pids_limit: 256`,
  `init` and a read-only root. `HERMES_WRITE_SAFE_ROOT` covers
  `/workspace` plus exactly `/opt/data/SOUL.md`, `/opt/data/memories` and
  `/opt/data/skills`, so the agent can maintain its persona without
  `config.yaml`, `cron/`, `hooks/` or `plugins/` becoming writable; the Webapp
  file browser stays rooted at `/workspace`.
- `scripts/check-compose.sh` enforces that boundary, including the credential
  allowlist and the Webapp's `/workspace` file root. The black-box suite is
  `bash scripts/tests/check_compose_test.sh`; the disposable pinned-runtime
  fixture is `make t05-test`.
- The owner-only tailnet route and denial checks are in
  [hermes-access.md](../docs/runbooks/hermes-access.md) with the
  [policy fragment](../deploy/tailscale/hermes-core.hujson). The Webapp stays
  on `https://...:8443` with `webapp.public_url` set; the voice bridge reaches
  the API over internal `core-voice` (`http://core:8642`), local host checks
  use `127.0.0.1:8642`, and a separate `:8444` Serve route is added only if an
  external `/v1` client needs it. Never use `tailscale funnel`. Webapp sign-in
  and API bearer are separate credentials.
- Private backup and restore for the host `.env`, the durable `$HERMES_HOME`
  `.env` and Spotify `auth.json` is
  [hermes-credentials.md](../docs/runbooks/hermes-credentials.md). The Soloist
  key stays with Soloist; legacy credentials never enter this container.

## Model and search boundary

- `model.provider: opencode-go`, `model.default: deepseek-v4.1-flash`. OpenCode
  Go lists DeepSeek V4.1 Flash at **0 days** retention under a ZDR agreement
  renewed monthly; the agreement was valid through **2026-12-31** at the time
  of this pin. Re-check <https://opencode.ai/docs/go/#privacy> before changing
  the pin or model.
- Every auxiliary task in `config.yaml` is pinned to the same provider/model:
  `vision`, `web_extract`, `tts_audio_tags`, `title_generation`,
  `session_search`, `compression`, `background_review`. `auto` is deliberately
  not used, because it could choose another keyed provider.
- `fallback_providers: []`: a failed primary turn fails visibly instead of
  moving the transcript to a provider with different retention terms.
- Only `OPENCODE_GO_API_KEY` is passed into this container. No
  `OPENROUTER_API_KEY`, Gemini, or other provider key is present.
- `web.search_backend: searxng` with `SEARXNG_URL=http://web-search:8080`.
  `web.extract_backend: firecrawl` with
  `FIRECRAWL_API_URL=http://firecrawl-api:3002`, the self-hosted stack in
  [docker-compose.yml](../docker-compose.yml) (ADR-0010). With no API key and
  no `SEARXNG_ENDPOINT`, the local Firecrawl instance is extract-only and
  cannot answer search. `web.keyless_fallback: false` and
  `web.keyless_rescue: false` keep requests off Exa/Parallel/Firecrawl cloud
  and Keenable, so a backend failure stays visible instead of falling through
  to a hosted vendor.
- Firecrawl is optional at runtime. `core` does not `depends_on` it, so an
  unhealthy extract stack cannot block the gateway, Fast path, timers or
  Webapp; `web_extract` just fails like `web_search` does when SearXNG is
  down.

## Config keys checked on v1.0.0

The pinned image's schema is `_config_version: 57`. Verified keys:

- `model.provider`, `model.default`
- `auxiliary.<task>.provider|model|enabled`
- `fallback_providers` (empty list)
- `web.search_backend`, `web.extract_backend`, `web.keyless_fallback`,
  `web.keyless_rescue`
- `terminal.backend`, `terminal.cwd`
- `webapp.enabled|host|port|public_url`
- `gateway.api_server.enabled|host|port`
- environment: `API_SERVER_KEY`, `OPENCODE_GO_API_KEY`, `SEARXNG_URL`,
  `FIRECRAWL_API_URL`, `HERMES_WRITE_SAFE_ROOT`,
  `HERMES_DASHBOARD_BASIC_AUTH_*`, `HERMES_DASHBOARD_FILES_ROOT`

The Clanka entrypoint reads `CLANKA_CORE_WEBAPP_PUBLIC_URL` to provision
Hermes's `webapp.public_url` setting.

The pinned image's docs, not the v0.23.3 spike, are the source for these;
`docs/evidence/t01-hermes-core.md` records the live checks.

## Integrations (T-04)

The core image carries no integration credential. `core/provision.py` turns
the private `CLANKA_*` opt-ins into durable settings on each boot:

- **GitHub**: `mcp_servers.github` calls the official hosted
  `https://api.githubcopilot.com/mcp/readonly` endpoint with
  `X-MCP-Readonly: true` and a fixed `X-MCP-Tools` read list. Hermes registers
  only that same list. The fine-grained token is written to
  `$HERMES_HOME/.env` as `GITHUB_MCP_TOKEN`; the config holds
  `Bearer ${GITHUB_MCP_TOKEN}`.
- **Spotify**: the official plugin at catalog revision
  `f814c83d070944b376f16b20379867d64cef3d4b` is vendored under
  `core/plugins/spotify`. With `CLANKA_SPOTIFY_ENABLED=true` it is seeded once
  into `$HERMES_HOME/plugins/spotify` (an existing tree wins) and the
  `spotify` toolset is added to the Webapp and voice API. Its PKCE login and
  tokens live in the Hermes home, separate from Soloist's receiver key.
- **Lights**: `mcp_servers.lights` points at the resident
  `http://lights:8790/mcp` service with a service-local bearer. Only
  `lights_list` and `lights_set` are registered.
- **ntfy**: the native platform is enabled only with an explicit topic; the
  topic, server and optional token are written to the durable `.env` and
  `platforms.ntfy.extra`. A legacy `NTFY_TOPIC` folded into the shared `.env`
  is not passed to this container.

A legacy value in the shared `.env` cannot enable an integration: Compose
passes only the prefixed switches and the entrypoint removes the process
copies before the gateway starts. [Deploy steps](../docs/deploy.md#hermes-integrations-t-04)

## Rollout and rollback

The service follows the stack conventions: `clanka/core:${CLANKA_TAG_CORE:-${GIT_SHA:-dev}}`,
`restart: unless-stopped`, a local-only healthcheck, and the hardened
capability block enforced by `scripts/check-compose.sh`.

`scripts/image-keys.py` keys this image on the `core/` tree, including the
Dockerfile. A config or pin change therefore produces a new `key-<content-key>`
tag, and the normal deploy selects it with `CLANKA_TAG_CORE=key-<key>`. A
rollback via `scripts/deploy.sh <commit>` reuses the previous commit's keyed
image while keeping `hermes-home`, so the transcript, memory and skills survive.
Because the upstream digest is in the Dockerfile, changing the pin is a new
content key, not a silent upstream update.

```sh
# Convention check (no Docker needed)
bash scripts/check-compose.sh

# Build and inspect the resolved base
docker compose build core
docker image inspect clanka/core:dev --format '{{.Id}}'

# Health and auth shape
curl -s http://127.0.0.1:8642/health
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8642/v1/models          # 401
curl -s -H "Authorization: Bearer $CLANKA_CORE_API_KEY" http://127.0.0.1:8642/v1/models
```

The shared-session, provider, search and replacement proof is in
[`docs/evidence/t01-hermes-core.md`](../docs/evidence/t01-hermes-core.md).
The Pi is not touched by T-01; arm64 runtime behavior is a T-06 proof, and the
arm64 digest above is registry evidence.
