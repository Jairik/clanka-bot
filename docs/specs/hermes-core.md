# Spec: clanka v2, Hermes core

Decision record: [ADR-0009](../adr/0009-hermes-is-the-core.md). Agreed 2026-12-08.

## Outcome

Say **clanker** on the Pi, or open a browser anywhere on the tailnet, and you reach the same Hermes Agent: same memory, sessions, skills and tools. Everything runs on the Pi except model inference, which goes to OpenCode Go.

## Decisions

| Decision | Choice |
| --- | --- |
| Hermes version | **v1.0.0**, digest-pinned. v1.0.0 shipped 2026-12-08; re-check the spike's v0.23.3 config keys and endpoints against it while building `core`. |
| Voice bridge language | Go, salvaged from `assistant/`; free to adapt later |
| Hermes toolsets | Terminal and file on; the container is the sandbox (accepted, see Core) |
| Browser client | Hermes Webapp, no custom build |
| Pi RAM | Accepted; no budget gate |
| Delivery | One PR: core, voice, integrations, then deletion |
| Naming | Keep "clanka" and the single `clanker` wake word |

## Architecture

```mermaid
flowchart LR
  subgraph Pi["Pi (Tailscale)"]
    H["core: Hermes Agent<br/>SOUL.md, memory, skills, cron<br/>API :8642"]
    V["voice (Go): wake → STT → Hermes → TTS<br/>+ speaker MCP"]
    W[wakeword] --- V
    S[stt Parakeet] --- V
    T[tts Pocket] --- V
    M["mcp/*: github, spotify,<br/>lights, ntfy"]
    X[SearXNG]
    SO[soloist]
    V -->|/v1 stream + session key| H
    H -->|MCP| M
    H -->|MCP: speak, play_sound, set_volume| V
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
| `core/` | config | Hermes image pin, `config.yaml`, `SOUL.md`, `skills/`, MCP server list, persistent `HERMES_HOME` volume, API on `:8642` |
| `voice/` | Go | Pulse mic → `clanker` wake → Parakeet STT → Hermes `/v1` stream → Pocket TTS, Spotify ducking, earcons. Serves a speaker MCP (`speak`, `play_sound`, `set_volume`) so Hermes cron and tools can talk aloud. Salvaged from `assistant/internal/{wyoming,audio,playback,sound}`. |
| `services/` | existing | `wakeword`, `stt`, `tts`, `searxng`, `soloist`, unchanged |
| `mcp/` | mixed | Only where Hermes has no built-in. Official `github-mcp-server`; a resident Python BLE lights MCP (one long-lived Bleak process, fixing the per-write cold start). Spotify uses Hermes's official `spotify` plugin and ntfy is a native Hermes platform, so neither needs an MCP. |
| `clients/web/` | adopted | Hermes's own **Webapp** (gateway `:9120`, basic-auth provider), served with `tailscale serve`. Config only. Fallback: Open WebUI `main-slim`. |
| `clients/apple/` | later | iPhone and Watch app on the same `/v1` API |
| `deploy/` | existing | Compose, `deploy.sh`, Tailscale config, `check-compose.sh` least-privilege rules |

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
- Terminal and file toolsets on. The container is the sandbox: `terminal.cwd` and `HERMES_WRITE_SAFE_ROOT` limit writes to the workspace, but reads are not path-confined, so the container holds no host paths, docker socket, D-Bus, or secrets beyond what Hermes itself needs.
- API reachable only over the tailnet, behind `API_SERVER_KEY` and a Tailscale ACL limited to the owner's devices (absorbs #128).

### Voice

- One wake word, `clanker`. Earcon on wake.
- Silero VAD endpointing, Parakeet transcription, unchanged.
- Replies stream from Hermes and are spoken one sentence at a time; Spotify ducks while speaking.
- Voice streams through `/v1/chat/completions` (or `/api/sessions/{id}/chat/stream` for typed tool events) with a fixed `X-Hermes-Session-Id`, so it continues the same conversation the browser sees. Memory is profile-wide either way.
- Speaker MCP lets Hermes speak unprompted. Cron jobs call `speak` during their run (`enabled_toolsets: [mcp-voice]`, `deliver: local`); Hermes has no MCP delivery target.

### Browser client

- The Hermes Webapp reaches the full Hermes surface (chats, sessions, tools, skills, cron, files) from the desktop.
- The separate `hermes dashboard` stays off (+~229 MiB, deprecated in v1.0.0).
- No custom build in this phase.

### Integrations

- GitHub through `github-mcp-server`; BLE lights through `mcp/lights`; Spotify through the Hermes `spotify` plugin; ntfy as a native Hermes platform.
- Calendar (#511) follows later via the bundled `google-workspace` skill or a calendar MCP.

## Delivery

One PR on `feat/hermes-core`, one commit (or small series) per checkbox, deletion last so the diff reads as "new things, then old things removed".

- [ ] `core`: Hermes boots with persistent memory, OpenCode Go and SearXNG, answers `/v1` over the tailnet
- [ ] `voice`: "clanker, what's the weather" is answered aloud with streamed TTS and the wake earcon
- [ ] A Hermes cron job ("remind me in 2 minutes") speaks through the speaker MCP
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
| Terminal toolset means shell inside the container | Container confinement plus tailnet-only API and ACL |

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
