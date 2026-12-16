# lights

One resident Bleak process that drives the saved BLE controllers for Hermes,
plus an optional minimal OpenRGB SDK client for a desktop controller. It
replaces the Go assistant's per-write Python helper with the same wire
protocols and the same saved-device model.

## Why a service

The legacy helper was already long-lived, but it was spawned and supervised by
the Go assistant. T-04 removes the Go tools, so the BLE work needs its own
home: one process keeps the BlueZ clients connected, and a small MCP endpoint
exposes the light operations and saved presets to Hermes.

## Surface

| Tool | Purpose |
| --- | --- |
| `lights_list` | Names, protocols and the last transport outcome. Addresses stay out of tool results. |
| `lights_set` | `power` (`on`/`off`), `color` (`#rrggbb`), `brightness` (`0`-`100`), `mode` (`rainbow`/`pulse`/`strobe`, BLE only); `device` is a saved name or omitted for all. |
| `lights_presets` | List the saved presets (scenes) from the web page. Managed on the web page; Hermes can list and apply them. |
| `lights_apply_preset` | Apply one saved preset by exact `name`. |

There is deliberately no scan tool. A model cannot enumerate nearby devices or
reach an address that is not in the configured list.

The HTTP endpoint is a stateless Streamable HTTP MCP implementation with a
bearer token of at least 16 bytes. Compose publishes it on host loopback
(`127.0.0.1:8790`) for bare Hermes, and the internal `core-lights` network
still carries it for the Docker `core`. The optional web page on `:8791` is
also loopback-only; see [deploy/hermes/README.md](../../deploy/hermes/README.md#lights). A missing token leaves the MCP
endpoint disabled while `/healthz` stays green, so a non-BLE deploy does not
flap.

## Effects API (for alarmd)

The same bearer-protected listener also serves a non-MCP JSON API for the
alarm daemon (not exposed to Hermes). A disabled service answers 503, unknown
routes 404, and bad input 400 `{"error": "..."}`.

- `GET /v1/effects` lists stored effects (`owner`, `kind` and spec), the active
  owner, saved preset names, modes and whether a baseline is known.
- `PUT /v1/effects/<owner>` stores a `sunrise` ramp (`start`, `end` epoch
  seconds, duration 60-7200 s, driven from the wall clock) or a one-shot
  `scene` (`pulse`/`rainbow`/`strobe`, `#rrggbb`, `preset:<name>`, or
  `sunrise-end`), with `after` = `baseline` (default), `keep` or
  `preset:<name>`. Repeating the same spec is idempotent and does no writes; a
  changed owner becomes the active top of the stack.
- `DELETE /v1/effects/<owner>?restore=...` removes an owner, re-applies the new
  top if another remains, or restores its `after` (or the query override).
  Baseline restore replays the last user-set state per light and switches
  lights with no known baseline off.
- `POST /v1/prepare {"seconds": 1..600}` connects every BLE light on demand in
  the background and holds links against idle expiry for that long.

Sunrise ramps write power on, the first wall-clock colour and brightness 100
once, then colour-only steps every 5 s (at most every 30 s while the Echo sink
is RUNNING). Failed ramp steps are never queued for background retry. User
commands through MCP, the web page or a preset cancel all effects without
restoring and become the new baseline persisted in
`LIGHTS_STATE_DIR/baseline.json`.

## Configuration

| Variable | Meaning |
| --- | --- |
| `LIGHTS_MCP_TOKEN` | Required service-local bearer (16+ bytes). |
| `LIGHTS_DEVICES` | JSON array of `{address, name, protocol}`. `protocol` is `lotus` (ELK-BLEDOM), `bledob` (ELK-BLEDOB framing) or `happy`; at most 20; canonical `AA:BB:...` addresses. |
| `LIGHTS_OPENRGB_DEVICES` | Optional JSON array of `{host, port, name, controller}`. The host must be reachable from the `lights-egress` bridge; port defaults to 6742. |
| `LIGHTS_IDLE_SECONDS` | Drop an idle BLE client after this many seconds (default 60). `0` keeps every BLE light connected while audio is idle and reconnects with backoff; Compose defaults to `0`. |
| `LIGHTS_AUDIO_SINK` | Echo Dot's PipeWire sink name (Compose defaults to `bluez_output.5C_41_5A_94_78_A3.1`). Background reconnects pause while that sink is `RUNNING`; empty disables the check. |
| `LIGHTS_RETRY_TTL` | Seconds a failed BLE command keeps retrying in the background (default 600; `0` disables). |
| `LIGHTS_STATE_DIR` | Writable directory for the web page presets (`presets.json`) and alarm baseline (`baseline.json`). Empty hides presets and keeps the baseline in memory only. Compose mounts the `lights-state` volume at `/state`. |
| `LIGHTS_MCP_ADDR` | Listen address, default `:8790`. |
| `LIGHTS_WEB_ADDR` | Optional browser page and JSON API (`/`, `GET /api/lights`, `POST /api/set`, `/api/presets`, `/api/preset`), off when empty. Compose sets `:8791`. No login: publish it on loopback and reach it through `tailscale serve`. |

Copy the legacy `lights.devices` setting into `CLANKA_LIGHTS_DEVICES` in the
private Compose `.env`; see `.env.example`. OpenRGB controllers go in
`CLANKA_LIGHTS_OPENRGB_DEVICES`; see [docs/openrgb.md](../../docs/openrgb.md).
The container mounts the host BlueZ system bus and runs as the same host UID
the legacy assistant used. The Compose policy allows that mount only for
`assistant` and `lights`.

## Reliability

Every BLE command is an absolute state, so a failed write is retried once on
a fresh link. Writes use an ATT write-with-response when the characteristic
offers one, so a dead link fails instead of dropping the command silently.
Writes to one controller are spaced 300 ms apart (ELK firmware drops
back-to-back packets); different controllers still run in parallel.

Connects use BlueZ's existing D-Bus device object instead of constructing
`BleakClient(address)`, which runs a 100% duty-cycle active scan before every
connect and starves A2DP and the other LE links. A scan is only a fallback when
BlueZ has not seen the saved controller yet.

With `LIGHTS_IDLE_SECONDS=0` the keepalive never drops a working link. While
the Echo's PipeWire sink (`LIGHTS_AUDIO_SINK`) is `RUNNING`, background
reconnects pause; a command that arrives during playback still connects on
demand and writes immediately on an existing link. Lost or failed background
connects back off exponentially (3 s doubling to 5 min) and a single connect
runs at a time. A controller that connected in the last 10 minutes is retried
at least every 30 s (plus jitter) so an unstable link does not sit offline;
one that has not connected for 10 minutes keeps the full 5-minute cap. Audio
state comes from the shared Pulse socket mounted read-only; if it cannot be
read, the service fails open and continues the backoff keepalive.

A BLE command that still fails is queued for that light and retried in the
background: after 3 s, then 5 s longer each time (3, 8, 13 … 58 s), then
once a minute. Those background retries also yield while audio is playing.
Only the latest wanted state is kept (a new colour replaces a queued colour;
"off" replaces everything), a later successful command settles the queue, and
the queue expires after `LIGHTS_RETRY_TTL` seconds (default 600; `0` disables
retries) so a light never changes long after the request. The web page tags a
light "retrying…" while it has a queued command.

## CLI presets

`scripts/lights-ctl.py presets` lists the presets saved from the web page and
`scripts/lights-ctl.py preset --name NAME` applies one; the TUI binds this to
`p`. Both go through the page's loopback API, so all three share one list.

## Protocol parity

The encoders are a direct port of `assistant/internal/lights/protocol.go` and
are pinned by the same byte vectors in `tests/test_lights.py`. The HappyLighting
brightness write still scales the last colour, and a fresh process with no
known colour sends grey, matching the old cold-start behaviour. Colour
memory is in-process only; the legacy settings row was not copied, so a restart
forgets it.

## Tests

```sh
python3 -m unittest discover -s mcp/lights/tests -p 'test_*.py'
```

The tests use fake Bleak clients and a fake `pactl`: two writes reuse one
connection, a lost link reconnects with up to three connect attempts, an idle
connection is dropped, background connects back off and yield to audio, known
BlueZ devices connect without scanning, audio probe failures fail open, and
the MCP bearer and tool filter are enforced.
