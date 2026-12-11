# T-02 Hermes voice verification

## Signed-in Webapp overlap

The local check used Hermes v1.0.0, the stock Webapp, a fake provider, and a
disposable API-owned transcript. At the runtime's default busy input policy,
browser text was persisted but the browser reply did not finish following a
targeted stop. The observation reproduced with the runs and session-stream
voice endpoints.

With `display.busy_input_mode: queue`, the following checks passed in a fresh
transcript:

1. An authenticated `POST /v1/runs` turn was active on the API-owned session.
2. The signed-in stock Webapp showed one queued turn after submission. The
   database held one queued admission and zero executed user messages for it.
3. `POST /v1/runs/{id}/stop` canceled the voice-owned run. Polling returned
   `cancelled` for that ID.
4. The Webapp displayed the browser reply. The admission settled once with
   one browser user message and one assistant reply on the shared transcript.

The protocol documentation describes how the busy input policy handles a
mid-turn `prompt.submit`. [Pinned programmatic integration guide](https://github.com/NousResearch/hermes-agent/blob/v1.0.0/website/docs/developer-guide/programmatic-integration.md)

## Staging and config

- The staging tests verified the normal handoff, return to the legacy owner,
  and preservation or restoration of legacy audio when a required image is
  absent, a stop fails, the stage is unhealthy, or another voice owner exists.
- The pinned entrypoint added the speaker registration to an existing Hermes
  home and preserved the other settings, comments, and private environment
  mode. A repeated boot kept one speaker registration.
- An existing home's display preferences survived migration to the queue
  default. A repeated boot also preserved an explicit operator override.

## Integrated local checks

The selected bridge passed the voice race suite, vet, the Compose policy
check, and the pinned fixture. The fixture exercised sentence-to-TTS ordering,
targeted cancellation before the first delta, and restart recovery. Recovery
stopped the voice-owned run and rejected a marker for another session.

A native one-shot cron job with `enabled_toolsets: [mcp-voice]` and
`deliver: local` completed successfully. The speaker synthesized the reminder
once and cron wrote a visible result to its local output directory.

## Abrupt core restart

The independent verifier found that a hard kill left a voice run in `unknown`
and that the ordinary stop returned HTTP 409. Recovery now submits the run's
admission ID and execution generation to the pinned `resolve-unknown` endpoint
after checking session ownership. It confirms cancellation with a separate
status read. The regression exercises a core hard kill in a disposable Compose
project and checks that recovery refuses a mismatched session.

The pinned runtime can keep the previous session's turn lease for up to five
minutes after a hard kill. A later admission waits for that lease to expire.
The regression passed after the lease expired and the next turn completed on
the same session. The pinned fixture also passed the streaming, cancellation,
overlap, speaker MCP, and one-shot cron checks.

The fresh independent recheck passed locally. The pinned runtime rejected an
incorrect admission ID and a stale execution generation without changing the
orphaned run. After killing the core during a live synthetic provider stream,
the verifier resolved the owned run and observed the next turn complete on the
same session after lease expiry. The automated regression now waits for the
first streamed reply delta before killing the core, so the turn has acquired
its lease.

## Pi preflight

- Both candidate images reported `linux/arm64` and started disposable test
  processes on the Pi. The pinned core answered a synthetic turn through
  OpenCode Go using the scoped Pi credential.
- The native bridge registered a session with the pinned core, which discovered
  `speak`, `play_sound` and `set_volume` over authenticated MCP. This probe
  disabled capture and used a null audio sink. It passed again after rebuilding
  the arm64 voice image with the crash recovery fix.
- The staged Compose configuration resolved the required services and images.
  The legacy assistant remained the only running audio owner during preflight.
- The hands-on wake word, audible playback, barge-in, Spotify restore and cron
  checks require a coordinated Pi test window.
