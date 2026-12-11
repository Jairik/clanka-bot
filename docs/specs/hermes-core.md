# Spec: clanka v2, Hermes core

Decision record: [ADR-0009](../adr/0009-hermes-is-the-core.md). Agreed 2026-12-08.

## Outcome

Say **clanker** on the Pi, or open a browser anywhere on the tailnet, and you reach the same Hermes Agent: same memory, sessions, skills and tools. Everything runs on the Pi except model inference, which goes to OpenCode Go.

## Decisions

| Decision | Choice |
| --- | --- |
| Hermes version | Stable channel, installed bare with Hermes's own installer; **v1.0.1** on the Pi since 2026-12-10. Updates go through `hermes update` (amended 2026-12-10). |
| Voice | Hermes's built-in wake word, STT and TTS on the CLI surface; no Go bridge (amended 2026-12-10) |
| Hermes toolsets | Terminal and file on; the `hermes` user plus a systemd sandbox drop-in is the sandbox (amended 2026-12-10, see Core) |
| Browser client | Hermes Webapp, no custom build |
| Pi RAM | Accepted; no budget gate |
| Delivery | One PR: core, voice, integrations, then deletion |
| Naming | Keep "clanka" and the single `clanker` wake word |

## Architecture

```mermaid
flowchart LR
  subgraph Pi["Pi (Tailscale)"]
    H["core: Hermes Agent<br/>SOUL.md, memory, skills, cron<br/>API :8642"]
    V["hermes-voice: Hermes CLI wake surface<br/>openWakeWord → faster-whisper → Piper"]
    M["mcp/*: github, spotify,<br/>lights, ntfy"]
    X[SearXNG]
    SO[soloist]
    V -->|same HERMES_HOME| H
    H -->|MCP| M
    H --> X
    M --> SO
  end
  D["clients/web (Hermes Webapp :9120)"] -->|tailscale serve| H
  P["clients/apple (later)"] -.-> H
  H -->|model| OC[(OpenCode Go)]
```

## Repository layout

| Path | Language | Responsibility |
| --- | --- | --- |
| `core/` | config | Hermes `config.yaml`, `SOUL.md`, `skills/` and MCP server list, applied to the bare install's `HERMES_HOME` (`/home/hermes/.hermes`); API on `127.0.0.1:8642` |
| `voice/` | none | Dropped (amended 2026-12-10). Hermes's built-in voice runs as `hermes-voice.service`, see [`deploy/hermes`](../../deploy/hermes/README.md). |
| `services/` | existing | `searxng` and `soloist`, unchanged. `wakeword`, `stt` and `tts` retire once native voice is accepted. |
| `mcp/` | mixed | Only where Hermes has no built-in. Official `github-mcp-server`; a resident Python BLE lights MCP (one long-lived Bleak process, fixing the per-write cold start). Spotify uses Hermes's official `spotify` plugin and ntfy is a native Hermes platform, so neither needs an MCP. |
| `clients/web/` | adopted | Hermes's own **Webapp** (gateway `:9120`, basic-auth provider), served with `tailscale serve`. Config only. Fallback: Open WebUI `main-slim`. |
| `clients/apple/` | later | iPhone and Watch app on the same `/v1` API |
| `deploy/` | existing | Compose for the remaining containers, `deploy/hermes` (bare Hermes units, sandbox drop-in, shared Pulse socket), Tailscale config |

## Removed

- Go deterministic core: router, phrasebook, pipeline, toolpolicy, wording, persona, conversation, briefing, focus, quiet, and all Go Tools under `assistant/tools/`.
- `embed` service (no Fast path to serve).
- Dashboard: `assistant/web`, `dashboard-web`, `internal/dashboard`, settings and secrets APIs, wake-sample recording and threshold UI.
- Second wake model, the wake-free stop model, `demo/`, latency and RAM benchmark scripts, spikes, Map 2 specs.
- ADR-0001 to 0008 move to `docs/adr/archive/`.

## Requirements

### Core

- Hermes boots from `core/` with a persistent `HERMES_HOME` volume (memory, sessions, skills survive redeploy).
- Provider `opencode-go`, zero-retention models only; key in the Pi's private `.env`.
- `web_search` backed by the self-hosted SearXNG, with `web.keyless_fallback: false` so queries never reach external search vendors.
- Terminal and file toolsets on. The sandbox is the dedicated `hermes` user under systemd (`NoNewPrivileges`, `ProtectHome=tmpfs`, `ProtectSystem=strict`, no `docker` group). `terminal.cwd` and `HERMES_WRITE_SAFE_ROOT` point at `/home/hermes/workspace`. Reads are confined to `/home/hermes` only by the hidden homes, so nothing else of value lives there. Runbook: [`deploy/hermes`](../../deploy/hermes/README.md).
- API reachable only over the tailnet, behind `API_SERVER_KEY` and a Tailscale ACL limited to the owner's devices (absorbs #128).

### Voice

Amended 2026-12-10: Hermes's own voice pipeline replaces the Go bridge.

- One wake word, `clanker`, through Hermes's openWakeWord engine with the existing `clanker.tflite` (`wake_word.sensitivity: 0.7`).
- STT: Hermes local (faster-whisper `base`, Silero VAD). TTS: Hermes Piper (`en_US-lessac-medium`), streamed by sentence.
- `hermes-voice.service` runs the Hermes CLI wake surface in tmux on the Pi mic and speaker, with `wake_word.start_new_session: false` so follow-ups continue the same conversation.
- Still open: Spotify ducking, a wake earcon, and speaking from cron. Use a Hermes primitive first; add a small MCP only if none exists.

### Browser client

- The Hermes Webapp reaches the full Hermes surface (chats, sessions, tools, skills, cron, files) from the desktop.
- The separate `hermes dashboard` stays off (+~229 MiB, deprecated in v1.0.0).
- No custom build in this phase.

### Integrations

- GitHub through `github-mcp-server`; BLE lights through `mcp/lights`; Spotify through the Hermes `spotify` plugin; ntfy as a native Hermes platform.
- Calendar (#511) follows later via the bundled `google-workspace` skill or a calendar MCP.

## Delivery

One PR on `feat/hermes-core`, one commit (or small series) per checkbox, deletion last so the diff reads as "new things, then old things removed".

- [x] `core`: Hermes boots bare with persistent memory, OpenCode Go and SearXNG, answers `/v1` on the Pi (2026-12-10)
- [ ] `voice`: "clanker, what's the weather" is answered aloud through Hermes's native voice
- [ ] A Hermes cron job ("remind me in 2 minutes") speaks aloud on the Pi
- [ ] A voice turn shows up in the Hermes Webapp and can be continued there (same `X-Hermes-Session-Id`); if API-created sessions don't appear in the sidebar, note it in the PR and keep the shared session id
- [ ] GitHub, Spotify and lights work through MCP
- [ ] Old Go assistant, `embed`, Dashboard, extra wake models, `demo/` and dead scripts deleted; ADRs archived
- [ ] `make test` and `check-compose.sh` pass; a Pi deploy passes health checks

## Risks

| Risk | Mitigation |
| --- | --- |
| One very large PR | Commit per checkbox, deletion last, before/after diagram in the PR body |
| Voice latency with no Fast path | Sentence-streamed TTS, wake earcon, compare against the current Pi baseline |
| Hermes releases move fast; spike researched v0.23.3 | Digest-pin v1.0.0; verify config keys, Webapp and API endpoints against the v1.0.0 docs first |
| Terminal toolset means a shell as `hermes` on the Pi | systemd sandbox drop-in, no sudo or docker from the service, loopback-only API and Webapp behind `tailscale serve` |
| Native voice runs on the CLI surface, not the gateway | `hermes-voice.service` keeps it in tmux; voice turns are a CLI session, so check they appear in the Webapp |
| faster-whisper `base` is slower than Parakeet (3.8 s warm for a 3 s clip on the Pi) | Compare against the Parakeet baseline; switch to a `command` STT provider only if it loses |

## Spike results

Full report: [hermes-core-spike](../research/hermes-core-spike.md) (#540).

- Hermes ships a browser **Webapp** on the gateway; it is the adopted client.
- The API streams tool progress (`hermes.tool.progress`, or typed `tool.*` events on the sessions stream). `X-Hermes-Session-Id` shares a conversation across clients; turns queue.
- Cron runs a full agent, so it calls `speak` directly; result delivery only targets gateway platforms.
- Checked in the PR, not up front: whether API-created sessions show in the Webapp sidebar (see Delivery).

## For the implementing session

- Work on `feat/hermes-core` in `../clanka-bot-hermes-core`. Epic #539; sub-issues #541–#546 (#540 spike closed).
- Read first: this spec, [ADR-0009](../adr/0009-hermes-is-the-core.md), [the spike](../research/hermes-core-spike.md), `docs/agents/machines.md` before touching the Pi.
- Order: #541 core → #542 voice → #543 Webapp → #544 integrations → #545 security → #546 deletion, one commit series each.
