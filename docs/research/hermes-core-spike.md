# Hermes core spike: UI, API, cron, toolsets, MCP

Researched 2026-12-08 against **Hermes Agent v0.23.3** (our pin; tag `v0.23.3`, docs read from the tagged tree).
**v1.0.0 was released on 2026-12-08**, the day of this research. Differences that matter here are noted inline.
Doc links below use `D` = `https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs`.

## Recommendations

1. **Use the Hermes Webapp as the browser UI, not a third-party chat app.** The gateway serves it on `:9120` from the same process as the API server. It is prebuilt in the image and uses the same sessions, memory, skills, cron and MCP. Don't run `hermes dashboard`: it is a second ~230 MiB process, and v1.0.0 deprecates it.
2. **Voice bridge → API server, with one fixed `X-Hermes-Session-Id`.** Use `/v1/chat/completions` with SSE, or `POST /api/sessions/{id}/chat/stream` for typed `tool.started/completed` events. Both surfaces share profile memory (MEMORY.md/USER.md) regardless of which session they use.
3. **Cron speaks through the agent, not through delivery.** An agent cron job can call our `speak` MCP tool during its run. Enable it with `enabled_toolsets: [mcp-voice]` and set `deliver: local`. Native delivery only targets gateway platforms. For phone push, use Hermes's built-in **ntfy platform** (`deliver: ntfy`).
4. **Treat the container as the sandbox.** Use `terminal.backend: local` inside the Hermes container, `terminal.cwd: /opt/data/workspace`, and `HERMES_WRITE_SAFE_ROOT=/opt/data/workspace:/opt/data`. Keep the container free of secrets the agent shouldn't see. Read and terminal access are not path-confined.
5. **SearXNG:** set `web.search_backend: searxng` and `SEARXNG_URL`, and set `web.keyless_fallback: false` so queries never fall through to Exa/Parallel/Firecrawl/Keenable.
6. **MCP adoption:** use the official `github-mcp-server` (arm64 image). Use the **official Hermes `spotify` plugin**, not a Spotify MCP. ntfy is a native Hermes platform. For Calendar, use the bundled `google-workspace` skill or `nspady/google-calendar-mcp` (no published image).
7. **Fallback UI** if the Webapp disappoints: **Open WebUI `main-slim`** with the connection header `{"X-Hermes-Session-Id": "{{CHAT_ID}}"}`.

## 1. Hermes's own browser UI

| | **Webapp** (recommended) | **Web Dashboard** (`hermes dashboard`) |
|---|---|---|
| What | Hermes Desktop workspace in a browser: chats, sessions, profiles, capabilities, scheduled jobs, files, terminal rail | Admin panel (config, keys, sessions, logs, cron, skills, MCP) plus a **Chat** tab that runs the real TUI over a PTY/xterm.js |
| Start | `webapp: {enabled: true, host: 0.0.0.0, port: 9120}` in config.yaml; the gateway serves it | `HERMES_DASHBOARD=1` in the image (s6-supervised), port 9119 |
| Auth | Loopback: one-use link from `hermes webapp`. Non-loopback: needs a dashboard auth provider, e.g. `HERMES_DASHBOARD_BASIC_AUTH_USERNAME/PASSWORD/SECRET`. **Refuses to start without one.** | Same providers. A non-loopback bind fails closed; `--insecure` is a no-op |
| Full agent? | Yes. "Chats run on that gateway … every surface sees one conversation with one queue" | Yes (full TUI). v1.0 moves dashboard chats into the gateway and **deprecates the dashboard** |
| RAM (measured) | Adds no process. The gateway with API server + Webapp was **~263 MiB RSS** idle | **+~229 MiB RSS** idle as a separate process |

The measurement was mine: v0.23.3 image on amd64 Docker, idle, no model configured, no chat turn. The container total was 481 MiB with both running. Arm64 numbers and per-chat growth were not measured.
Sources: [D/user-guide/desktop.md#use-the-desktop-workspace-from-a-browser](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/desktop.md), [D/user-guide/configuration.md (Webapp, Dashboard)](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/configuration.md), [D/user-guide/docker.md (Running the Webapp / dashboard)](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/docker.md), [D/user-guide/features/web-dashboard.md](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/features/web-dashboard.md), [v1.0.0 release notes](https://github.com/NousResearch/hermes-agent/releases/tag/v1.0.0).

## 2. API server (`hermes gateway`, `:8642`)

- **Enable:** set `API_SERVER_ENABLED=true` and `API_SERVER_KEY` (required even on loopback). Optional: `API_SERVER_HOST`, `API_SERVER_PORT`, `API_SERVER_CORS_ORIGINS`. The same keys also work under `gateway.api_server:`. Auth is `Authorization: Bearer <key>`.
- **Endpoints:**
  - `POST /v1/chat/completions` and `/v1/responses` (plus `GET`/`DELETE /v1/responses/{id}`)
  - `GET /v1/models`, `/v1/capabilities`, `/health`, `/health/detailed`
  - Runs: `/v1/runs` (+ `/{id}`, `/events` SSE, `/stop`, `/approval`, `/clarify`)
  - Jobs (cron): `/api/jobs*`
  - Sessions: `/api/sessions*` (list, create, messages, fork, `chat`, `chat/stream`)
  - Skills and toolsets discovery
- **Streaming:**
  - Chat Completions uses standard `chat.completion.chunk` SSE, plus a named `event: hermes.tool.progress` and inline tool indicators in the text. Turn these off with `gateway.platforms.api_server.tool_progress_events: false`.
  - Responses streams `function_call` and `function_call_output` items.
  - `/api/sessions/{id}/chat/stream` emits `assistant.delta`, `tool.started/completed/failed` and `run.completed|failed|cancelled`.
  - Every stream sends a `: keepalive` comment every 10 s.
- **Session keys:**
  - `X-Hermes-Session-Id` continues a transcript; history comes from state.db and the request body's history is ignored. It requires key auth.
  - Without it, Chat Completions derives a session from the system prompt plus the first user message.
  - `X-Hermes-Session-Key` (≤256 chars) is a stable conversation or memory scope (Honcho). It declares the conversation on `/v1/responses` and `/v1/runs`. On Chat Completions it only scopes memory.
- **Two clients, one session:** yes. Both send the same `X-Hermes-Session-Id` (or both use `/api/sessions/{id}/chat*`). Turns go through the gateway's durable admission queue, and continuation "loads history when the turn executes, after earlier queued work finishes". Built-in memory is profile-wide, so it is shared even across different sessions.
- **Concurrency cap:** `max_concurrent_runs` defaults to 10. Over the cap returns HTTP 429.
- **Security:** the docs warn that the API exposes the full toolset including terminal. The gateway logs a warning when the API binds to 0.0.0.0 with the `local` terminal backend.

Source: [D/user-guide/features/api-server.md](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/features/api-server.md). Code: `gateway/platforms/api_server_openai_routes.py` (`_handle_chat_completions`) and `api_server.py` (`_declared_conversation_session`).

## 3. Cron

- The gateway ticks every 60 s. Each due job runs in a **fresh `AIAgent` session with a normal tool list**. Toolsets come from, in order of precedence:
  1. the job's `enabled_toolsets`
  2. `platform_toolsets.cron`
  3. the defaults
- MCP servers appear as `mcp-<server>` toolsets, and preflight blocks a job whose named MCP server never connected. **So the job's agent can call `speak` directly**; prompt it to do so.
- Cron sessions cannot create cron jobs.
- In v1.0, unattended turns also refuse GitHub API writes, merges and pushes to `main`.
- **Delivery** of the final response is separate. Targets:
  - `local` (`~/.hermes/cron/output/`)
  - `origin`
  - gateway platforms (telegram, ntfy, homeassistant, email, sms, …)
  - `bot-chat`
  - `all`

  "The agent does not send messages itself."
- There is no MCP or webhook delivery target. Our options for audio:
  - (a) the agent calls `speak` during the run
  - (b) a custom **platform adapter plugin** so `deliver: voice` works ([D/developer-guide/adding-platform-adapters.md](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/developer-guide/adding-platform-adapters.md))
  - (c) a `no_agent` script job (scripts must live in `$HERMES_HOME/scripts/`) that POSTs to the bridge, with stdout delivered verbatim
- Execution and delivery status are tracked separately (`delivery_failed`).

Sources: [D/user-guide/features/cron.md](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/features/cron.md) (§How it works, §Delivery options, §No-agent mode, §Toolsets available to cron jobs), [D/user-guide/messaging/ntfy.md](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/messaging/ntfy.md).

## 4. Toolsets, search, MCP, HERMES_HOME

- **Terminal and file confinement:**
  - `terminal.cwd` sets the gateway and cron working directory.
  - `HERMES_WRITE_SAFE_ROOT` (colon-separated) hard-blocks `write_file` and `patch` outside its paths. The official image sets it to `/opt/data`.
  - Protected secret paths (`.env`, `mcp-tokens/`, `auth/…`) are always write-denied.
  - **But** the guards cover writes only. The `terminal` tool "can still `cat` or overwrite denied paths". With backends `docker` and `modal`, dangerous-command checks are skipped because the container is the boundary.
  - `terminal.backend: docker` inside our container would need the Docker socket, so don't use it. ([D/user-guide/security.md](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/security.md), [D/user-guide/features/tools.md](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/features/tools.md))
  - Restrict toolsets per surface with `platform_toolsets.<platform>` (e.g. `api_server`, `cron`). A list naming MCP servers gets only those, and `no_mcp` drops them all ([D/reference/toolsets-reference.md](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/reference/toolsets-reference.md)).
- **SearXNG:** set `SEARXNG_URL=http://searxng:8080` in `.env` and `web.search_backend: searxng` in config.yaml. SearXNG must have `search.formats: [html, json]`. It is search-only. `web_extract` needs another backend: self-hosted Firecrawl via `FIRECRAWL_API_URL`, or leave extract unset. **Set `web.keyless_fallback: false`**, or the keyless ring of external vendors is the last resort ([D/user-guide/features/web-search.md](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/features/web-search.md)).
- **MCP:**
  - `mcp_servers.<name>` takes `command`/`args`/`env`/`cwd` for stdio, or `url`/`headers` for HTTP/SSE.
  - It also takes `timeout`, `connect_timeout`, `lazy`, `idle_timeout_seconds`, `enabled`, a `tools` include/exclude filter, and OAuth (`hermes mcp login`, `--flow device` for headless).
  - Stdio servers get only their declared `env` plus a safe baseline.
  - A curated catalog lives in `optional-mcps/` (`hermes mcp install <name>`); GitHub isn't in it at v0.23.3.

  ([D/user-guide/features/mcp.md](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/features/mcp.md))
- **HERMES_HOME** is `/opt/data` in the image and is the single persistent volume. It holds:
  - `.env`, `config.yaml`, `SOUL.md`
  - `state.db` (SQLite WAL; must be a native volume, not virtiofs or NFS)
  - `sessions/`, `memories/`, `skills/`, `cron/`, `scripts/`, `hooks/`, `logs/`
  - `home/` (subprocess HOME), `mcp-tokens/`, `profiles/`

  `/opt/hermes` (the app) is read-only. **Never run two gateways on one data directory.** ([D/user-guide/docker.md#persistent-volumes](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/docker.md))
- **Image:** `nousresearch/hermes-agent:v0.23.3` is 1,110 MB compressed on arm64. v1.0.0 is 1,135 MB ([Docker Hub](https://hub.docker.com/r/nousresearch/hermes-agent/tags)).

## 5. Browser chat UI candidates (Pi 5 arm64)

| Rank | UI | arm64 image (compressed) | Extra services | Per-chat session header | Notes |
|---|---|---|---|---|---|
| 1 | **Hermes Webapp** | none (in Hermes image) | none | native | Full agent UI, shared queue, basic auth; measured ~0 extra RSS |
| 2 | **Open WebUI** `main-slim` | 221 MB (`main`: 1,345 MB) | none (SQLite) | `{"X-Hermes-Session-Id":"{{CHAT_ID}}"}` per connection | Documented by Hermes; tool progress shows inline. **Turn off title/tag/follow-up tasks** or they hit the same session |
| 3 | **LibreChat** | 865 MB | MongoDB (+ Meilisearch) | `headers:` with `{{LIBRECHAT_BODY_CONVERSATIONID}}` | Heaviest stack; listed in Hermes docs |
| 4 | **HF chat-ui** | 257 MB | MongoDB | not checked | `OPENAI_BASE_URL` |
| 5 | **LobeHub** (`lobehub/lobehub`) | 334 MB | Postgres 17 (+ Redis, S3) since 2.0 | not checked | Client-DB mode removed in 2.0; too heavy for a Pi |
| – | **NextChat** | 65 MB | none | static only | Image last pushed 2025-07-29; looks stale |

Sources: [Hermes API server "Compatible Frontends"](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/features/api-server.md), [Hermes Open WebUI guide](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/messaging/open-webui.md), [Open WebUI custom forwarded headers](https://docs.openwebui.com/reference/env-configuration/), [LibreChat custom endpoint headers](https://www.librechat.ai/docs/configuration/librechat_yaml/object_structure/custom_endpoint), [LobeHub 2.0 breaking changes](https://lobehub.com/docs/self-hosting/migration/v2/breaking-changes). I read image sizes from registry manifests on 2026-12-08.

## 6. MCP servers to adopt

| Need | Pick | Status (2026-12-08) | arm64 / Docker |
|---|---|---|---|
| GitHub | [github/github-mcp-server](https://github.com/github/github-mcp-server) | v2.3.0 (2026-11-24), very active, MIT | `ghcr.io/github/github-mcp-server` amd64+arm64; stdio. Use a fine-grained PAT |
| Spotify | **Hermes `spotify` plugin** ([docs](https://github.com/NousResearch/hermes-agent/blob/v0.23.3/website/docs/user-guide/features/spotify.md), [NousResearch/hermes-official-plugins](https://github.com/NousResearch/hermes-official-plugins)) | Maintained by Nous; PKCE OAuth; Premium for playback | Python in the Hermes image. MCP alternatives: marcelmarais/spotify-mcp-server (pushed 2026-11-16, no releases), varunneal/spotify-mcp (last push 2026-03) |
| ntfy | **Native Hermes ntfy platform** (`NTFY_*` env, `deliver: ntfy`) | Core | No MCP needed. MCPs exist: gitmotion/ntfy-me-mcp v1.5.0 (GPL-3.0, arm64 image), cyanheads/ntfy-mcp-server v2.4.3 |
| Google Calendar | Bundled **`google-workspace` skill**, or [nspady/google-calendar-mcp](https://github.com/nspady/google-calendar-mcp) | Skill: core. nspady: v2.8.1 (2026-10-29), MIT, ~1.2k stars | nspady ships a Dockerfile but **no published image**. Node, so it should build on arm64 (not verified). Hermes also handles Google-hosted Calendar MCP OAuth |

## Unknowns

- **Arm64 RAM under load.** I only measured on amd64 at idle with no model. Per-chat RSS, the Webapp with an open session, and MCP child processes still need `docker stats` on the Pi.
- **Whether API-server sessions show in the Webapp sidebar,** and whether a Webapp chat can be continued by the voice bridge by passing its session id. The docs imply one store, but I did not test it.
- **Open WebUI background tasks.** I did not test whether title/tag generation requests carry `{{CHAT_ID}}` and therefore append turns to the Hermes session.
- **The Webapp on a phone over Tailscale.** v1.0 adds service-worker notifications; mobile layout was not checked on v0.23.3.
- **Header placeholders** for HF chat-ui and LobeHub were not checked.
- **nspady/google-calendar-mcp on arm64** and its OAuth flow on a headless Pi were not verified.
- **v1.0.0 is hours old.** The dashboard is deprecated, `dashboard.sessions` defaults to `gateway`, and `/reload-mcp` is now `/reload mcp`. Re-check the API and cron docs before upgrading the pin.
