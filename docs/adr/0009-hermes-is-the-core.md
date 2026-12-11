# Hermes Agent is the core; the Go assistant shrinks to a voice bridge

Every request, spoken or typed, goes to one Hermes Agent running on the Pi. Hermes owns reasoning, memory, persona (`SOUL.md`), sessions, scheduling (cron), skills and tool calls. The Go assistant's deterministic layer is removed: the Fast-path router, phrasebook, semantic `embed` service, Go Tool registry, toolpolicy, briefing and the Dashboard. What remains of Go is `voice/`, a bridge that turns the wake word, transcription and speech into Hermes API calls and exposes the Pi's speaker to Hermes as an MCP server. Integrations become MCP servers, preferring maintained upstream ones. Clients (an adopted browser chat UI now, an Apple app later) talk to Hermes's OpenAI-compatible API over Tailscale. Only model inference leaves the Pi, through OpenCode Go.

We chose this because the deterministic pipeline was the main source of bugs, and most of it re-implemented what Hermes already ships. [agent-runtime research](../research/agent-runtime.md) chose a Go loop in November 2026 on the grounds that Hermes duplicates the middleware; with Hermes as the core, that duplication is what we delete.

**Status:** accepted 2026-12-08. Supersedes ADR-0001 through ADR-0008, which move to `docs/adr/archive/` in the gutting PR. Spec: [hermes-core](../specs/hermes-core.md).

## Considered Options

- **Keep the Go Fast path for simple commands, Hermes for the rest (the #520 plan):** rejected. Two decision layers meant two sets of bugs, a routing eval to maintain, and requests landing on the wrong side.
- **Rewrite the voice bridge in Python next to the Wyoming services:** rejected for now. The Go Pulse, Wyoming, playback and ducking code is tested and works on the Pi; it can be adapted later.
- **Build a custom browser client:** deferred. An adopted chat UI pointed at the Hermes API covers the desktop use case; a thin push-to-talk page can follow.

## Consequences

- **Contradicts ADR-0002** (single prompt builder, Local-only Tools). There is no Go prompt builder any more. The replacement privacy line: Hermes is the only process with model egress; it uses only OpenCode Go models listed with zero request retention; integrations that should never reach the model are simply not registered with Hermes.
- **Contradicts ADR-0003** (one SQLite store owned by the assistant). Hermes's persistent `HERMES_HOME` volume holds memory, sessions and skills.
- **Contradicts ADR-0006 and 0007 (UI artifact):** the Dashboard is removed; the Secrets page goes with it, so secrets live in the Pi's private `.env`.
- ADR-0001 (one owner of audio I/O) and ADR-0004 (Spotify plays through the Pi) survive in substance: `voice/` owns audio, `soloist` stays.
- Hermes's terminal and file toolsets are on but confined to the container and one `workspace` volume. The API is tailnet-only behind `API_SERVER_KEY` and a Tailscale ACL, because it exposes every enabled toolset.
- No Fast path means every request pays model latency. `voice/` streams replies into TTS sentence by sentence and plays an earcon on wake.
