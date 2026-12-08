# Spec: clanka v2, Hermes core

Decision record: [ADR-0009](../adr/0009-hermes-is-the-core.md). Agreed 2026-12-08.

## Outcome

Say **clanker** on the Pi, or open a browser anywhere on the tailnet, and you reach the same Hermes Agent: same memory, sessions, skills and tools. Everything runs on the Pi except model inference, which goes to OpenCode Go.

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
  D["clients/web (adopted UI)"] -->|tailscale serve| H
  P["clients/apple (later)"] -.-> H
  H -->|model| OC[(OpenCode Go)]
```

## Repository layout

| Path | Language | Responsibility |
| --- | --- | --- |
| `core/` | config | Hermes image pin, `config.yaml`, `SOUL.md`, `skills/`, MCP server list, persistent `HERMES_HOME` volume, API on `:8642` |
| `voice/` | Go | Pulse mic → `clanker` wake → Parakeet STT → Hermes `/v1` stream → Pocket TTS, Spotify ducking, earcons. Serves a speaker MCP (`speak`, `play_sound`, `set_volume`) so Hermes cron and tools can talk aloud. Salvaged from `assistant/internal/{wyoming,audio,playback,sound}`. |
| `services/` | existing | `wakeword`, `stt`, `tts`, `searxng`, `soloist`, unchanged |
| `mcp/` | mixed | Only where no maintained MCP exists. Official `github-mcp-server`; a Spotify MCP; a resident Python BLE lights MCP (one long-lived Bleak process, fixing the per-write cold start) |
| `clients/web/` | adopted | Off-the-shelf chat UI pointed at the Hermes API, served with `tailscale serve`. Choice comes from the spike. |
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
- `web_search` backed by the self-hosted SearXNG.
- Terminal and file toolsets on, confined to the container and a `workspace` volume: no host paths, no docker socket, no D-Bus.
- API reachable only over the tailnet, behind `API_SERVER_KEY` and a Tailscale ACL limited to the owner's devices (absorbs #128).

### Voice

- One wake word, `clanker`. Earcon on wake.
- Silero VAD endpointing, Parakeet transcription, unchanged.
- Replies stream from Hermes and are spoken one sentence at a time; Spotify ducks while speaking.
- Voice uses the same Hermes session as the browser, so context carries across.
- Speaker MCP lets Hermes speak unprompted (timers, reminders, cron results).

### Browser client

- An adopted UI reaches the full Hermes surface (chat, tools, sessions) from the desktop.
- No custom build in this phase.

### Integrations

- GitHub, Spotify control and BLE lights through MCP. ntfy push through a skill or small MCP.
- Calendar (#511) follows later as an MCP.

## Delivery

One PR on `feat/hermes-core`, one commit (or small series) per checkbox, deletion last so the diff reads as "new things, then old things removed".

- [ ] `core`: Hermes boots with persistent memory, OpenCode Go and SearXNG, answers `/v1` over the tailnet
- [ ] `voice`: "clanker, what's the weather" is answered aloud with streamed TTS and the wake earcon
- [ ] A Hermes cron job ("remind me in 2 minutes") speaks through the speaker MCP
- [ ] The adopted web UI on the desktop shares the voice session
- [ ] GitHub, Spotify and lights work through MCP
- [ ] Old Go assistant, `embed`, Dashboard, extra wake models, `demo/` and dead scripts deleted; ADRs archived
- [ ] `make test` and `check-compose.sh` pass; a Pi deploy passes health checks

## Risks

| Risk | Mitigation |
| --- | --- |
| One very large PR | Commit per checkbox, deletion last, before/after diagram in the PR body |
| Voice latency with no Fast path | Sentence-streamed TTS, wake earcon, compare against the current Pi baseline |
| Adopted UI RAM on a Pi 5 | Spike compares candidates before choosing |
| Hermes releases move fast | Digest pin, deliberate bumps |
| Terminal toolset means shell inside the container | Container confinement plus tailnet-only API and ACL |

## Open questions (spike)

Answered in [hermes-core-spike](../research/hermes-core-spike.md):

- Does the pinned Hermes ship its own web UI, and what does it cost on a Pi?
- Does the API stream tool-progress events, and how are sessions keyed and shared between clients?
- Can a cron job call an MCP tool directly, or does it need a skill wrapper?
- Which adopted UI and which upstream MCP servers to use.
