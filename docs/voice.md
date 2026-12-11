# Hermes voice bridge

`voice` owns the Pi microphone and speaker. It listens for `clanker`, plays the
wake earcon, sends microphone frames to Silero and Parakeet, and streams
completed sentences through Pocket TTS. The configured `VOICE_SESSION_ID`
identifies an API-owned chat the owner can continue from the stock Webapp
sidebar. [Pinned session proof](evidence/t01-hermes-core.md)

The core sets `display.busy_input_mode: queue` for the shared chat. A Webapp
prompt submitted during a voice reply waits as its own turn, so a targeted
voice stop can release the browser turn to run. The owner signs in and opens
that chat through the staged 8443 route in the
[Webapp runbook](deploy.md#hermes-webapp-over-tailscale-t03-staging).

The same speaker arbitrates reply audio and the authenticated `speak`,
`play_sound`, and `set_volume` MCP tools. To speak a reminder, create a one-shot
Hermes cron job with `enabled_toolsets: [mcp-voice]` and `deliver: local`. Ask
the job to call `speak` once. Local delivery saves the visible job result.

## Late-stream ducking

The bridge holds one refcounted duck for the duration of a reply. Music is
lowered on the local Pulse sink input whose application name matches
`VOICE_MUSIC_MATCH` (default `spotify`, Soloist's name), and restored when the
last holder releases. The Hermes core controls Spotify through the official
plugin; it never runs `pactl` and never decides the stream level.

A track started by the plugin can open its sink-input **after** the reply has
already ducked. While ducking is active, the bridge runs `pactl subscribe` and
on each `new` `sink-input` event reapplies the current level (with one short
second look), so the new stream is lowered before the next spoken sentence.
The reapply reads the refcount only while holding the same operation lock that
the restore uses. If the last release wins, the reapply sees zero holders and
does not touch the stream at all; if the reapply wins, the restore still runs
last. Either order ends at full volume, and a Pulse event that arrives after
the release cannot re-duck the music or override a user-set Spotify level.

The watcher is local to the voice container and starts only when ducking is
enabled (it is off in the null-sink fixture). It fails open: a missing
`pactl subscribe` logs one warning and speech continues.

## Stage during the migration

Use the running legacy Compose project name and its existing private `.env`.
Configure `CLANKA_CORE_API_KEY`, `VOICE_MCP_TOKEN`, and the Pi's OpenCode Go
credential. The Webapp uses the three `CLANKA_CORE_WEBAPP_*` values. Keep
`VOICE_SESSION_ID` stable and use the existing Pulse source, sink, and user
settings. [Environment settings](../.env.example)

Prepare the staged images before switching the audio owner. Keep the legacy
assistant and its images available for restart. Select the deployed content
tags in the environment when using prebuilt images.

```sh
# Build the images locally when the staged tags are missing.
docker compose -f docker-compose.yml -f docker-compose.voice.yml build

# Stage voice, inspect it, then restore the legacy audio owner.
bash scripts/voice-staging.sh up
bash scripts/voice-staging.sh ps
bash scripts/voice-staging.sh down
```

`up` checks the local images, stops the assistant, and waits for staged
services to become healthy. If voice fails to start, the script stops it and
restores the previously running assistant. `down` stops voice and starts the
legacy assistant from its preserved container. TTS keeps its existing
read-only voice-state mount, and the voice bridge has a separate run-state
volume.

## Verify

```sh
# Check the Go bridge, staging transitions, and Compose policy.
go -C voice test -race ./...
go -C voice vet ./...
bash scripts/tests/voice_staging_test.sh
bash scripts/check-compose.sh
```
