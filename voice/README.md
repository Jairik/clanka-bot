# voice

The Go voice bridge for the Hermes core. It owns the Pi microphone and speaker,
streams one API-owned Hermes session into Pocket TTS, and exposes the same
speaker through a local MCP server for Hermes cron and tool calls.

## Session and run ownership

One fixed, API-owned session id (`VOICE_SESSION_ID`, default `clanka-voice`) is
created with `POST /api/sessions` and reused across turns and restarts. The stock
Webapp lists that row, so the owner can continue the same transcript there.

Each utterance gets an explicit run admission.

```http
# Admit one turn on the configured shared session.
POST /v1/runs
{"input": "<transcript>", "session_id": "clanka-voice"}
Idempotency-Key: voice-<uuid>
```

The event stream (`GET /v1/runs/{id}/events`) is consumed while complete
sentences are spoken. A retry after a lost admission response reuses the same
idempotency key, so it recovers the original run instead of starting a second
turn.

Cancellation targets that run ID.

```http
# Stop this run, then poll for a terminal status or HTTP 404.
POST /v1/runs/{run_id}/stop
GET  /v1/runs/{run_id}
```

The bridge closes its local SSE reader first to free the microphone path, then
sends the stop and polls the status endpoint with an independent bound. A
terminal gateway status confirms that the voice run ended. The core's queue
policy gives a browser prompt its own admission and releases it to run once
the voice admission settles.

The admitted run id and its session id are written to
`VOICE_STATE_DIR/active-run.json` (mode 0600) immediately after admission. On
startup, the marker is settled before a new turn may claim ownership:

- A terminal status or HTTP 404 clears it.
- After a core crash, an `unknown` execution is resolved using the run's
  admission ID and execution generation. A terminal status then clears the marker.
- A mismatched session ID retains the marker and blocks the stop.
- A network or confirmation failure retains the marker for the next attempt.

The marker stores the two IDs needed for targeted recovery.

After an abrupt core crash, Hermes can hold the session's previous turn lease
for up to five minutes. A new turn can be admitted once the old run is resolved
and waits for that lease to expire before generating a reply.

## Pinned protocol limitation

The pinned v1.0.0 runtime has no lookup-by-idempotency-key or list-runs-by-session
route in this contract. If the process crashes or the network fails after the
admission request was sent but before any response or retry produced a run id,
the bridge cannot name the admitted run. It deliberately does not persist the
prompt and does not fall back to a session-wide stop. That run may continue
until Hermes settles it. The next voice turn queues behind it. A crash after the
admission response but before the marker write has the same narrow gap, which is
why the marker write follows admission immediately.

## Playback arbitration

One `playback.Arbiter` owns the speaker. Voice reply sentences, the wake earcon,
MCP `speak`, MCP `play_sound` and `set_volume` all take the same floor. Each
streamed reply sentence takes the floor for its own duration and releases it
between sentences, so an inline Hermes speaker call can run while the bridge
waits for the next model event.

Background speech is excluded only while the microphone capture phase is open
(wake earcon, listening and transcription). The hold is released before the
reply, which is what avoids a deadlock when Hermes invokes its own speaker tool
inline. `set_volume` runs through the same floor. `play_sound` and `speak` duck
music once they acquire it. A wake interrupts the current unit before its earcon.

## Deploy status endpoint

`VOICE_BUSY_ADDR` (Compose: `127.0.0.1:${CLANKA_VOICE_BUSY_PORT:-8789}`) enables
a container-loopback listener separate from the MCP server. It serves only
`GET /busy`:

```json
{"busy": true, "reasons": ["speaking", "reply", "music"]}
```

The reasons are `speaking` (speaker floor), `listening` (microphone capture),
`reply` (a reply turn in flight) and `music` (a matched Pulse stream, probed
with a short timeout). `scripts/deploy-watch.sh` queries it via `docker exec`
while `voice` runs, keeping both voice networks `internal: true` with zero host
port publications. `/mcp` stays on `VOICE_MCP_ADDR` (`:8788`) on the private
`core-voice` network. An empty `VOICE_BUSY_ADDR` disables the listener.

## Reply streaming and timing

Only `message.delta` / `assistant.delta` text reaches TTS. Tool events,
commentary, progress and error text are ignored. The chunker waits for complete
sentences. The remaining tail
is flushed only after `run.completed`. A failed or cancelled run drops its tail.
The SSE reader and TTS consumer are decoupled by a bounded sentence channel, and
a fatal playback error cancels the reader and stops the Hermes run.

Logs record `wake_to_earcon_ms` from the cue's first sink write and
`wake_to_first_audio_ms` from the first reply sink write.

## Local fixture

`tests/e2e/run.sh` builds the pinned core and the voice image, starts a disposable
Compose project with a synthetic provider and Wyoming TTS, and runs the opt-in
integration checks.

```sh
# Run against a disposable local Compose project.
bash voice/tests/e2e/run.sh
```

The fixture has no host Pulse socket, microphone or speaker mount. It covers
sentence-first TTS ordering, targeted cancellation with an overlapping
admission, barge-in before the first delta, restart-orphan cleanup, session
discoverability, the three speaker MCP tools, and native cron local delivery.
