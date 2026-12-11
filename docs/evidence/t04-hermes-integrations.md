# T-04 Hermes integrations verification

Local verification used the pinned Hermes v1.0.0 image, the official Spotify
plugin at the catalog pin and disposable Docker projects with synthetic data.
Separate Pi checks used native arm64 builds, disposable containers and private
credentials. The Pi kept its legacy audio owner throughout.

## Compose policy

| Check | Result |
| --- | --- |
| `bash scripts/check-compose.sh` | Passed for 12 services with zero warnings. |
| `bash scripts/tests/check_compose_test.sh` | 81 assertions passed, including three new BlueZ rules: lights must mount the system bus, and no other service may. |
| `docker compose config -q` | Passed. The `lights` service resolves only on the `lights` profile. |
| Deploy and voice staging tests | 154 deploy assertions passed. Staging stops the legacy BlueZ owner before lights starts, and rollback stops lights before restoring the legacy owner. |
| `make test` | Passed with Python 3.12 and the project dependencies, including all 114 STT/TTS tests. |

The lights service is the only new-stack service with
`/run/dbus/system_bus_socket`; the legacy assistant keeps its mount until
cutover. Core joins the internal `core-lights` network and has no host
publication for the lights endpoint.

## Provisioning and opt-in

`python3 -m unittest discover -s core/tests -p 'test_*.py'` passed 14 tests.
They pin:

- no integration is registered from a legacy `GITHUB_TOKEN`,
  `SPOTIFY_CLIENT_ID` or `NTFY_TOPIC` alone;
- GitHub is read-only in two places: the `/readonly` URL plus
  `X-MCP-Readonly`, and the nine-tool include list;
- the GitHub, lights and ntfy credentials are written to the durable `.env`
  (mode 0600) and `config.yaml` carries only `${NAME}`;
- a lights token shorter than 16 bytes leaves the server unregistered;
- ntfy needs an explicit topic and rejects invalid topic characters;
- the Spotify plugin is seeded once, enabled in the CLI and API server toolsets,
  and an explicit plugin disable wins;
- existing voice, display and webapp operator settings survive.

## Local fixture runner

`bash scripts/tests/t04_integrations_test.sh` (or `make t04-test`) builds the
real core and lights images and runs all four fixtures in disposable
containers/volumes on a private Docker network. It passed locally:

```text
t04-check: GitHub MCP: bearer present, read-only headers sent, two read tools registered, token redacted
t04-check: ntfy: native sender published the synthetic body to the controlled local endpoint
t04-check: Spotify: pinned plugin loaded offline and registered the seven tools
t04-check: Lights: resident service healthy, bearer enforced, exactly two tools
t04-check: all integration fixtures passed
```

## GitHub MCP auth and tool filtering

The fixture `core/tests/fixtures/mcp_fixture.py` stayed on a private Docker
network and recorded every request with the bearer redacted. The real pinned
gateway was started with a synthetic home and:

```text
MCP server 'github' (HTTP): registered 2 tool(s):
  mcp__github__get_me, mcp__github__get_file_contents
MCP: registered 2 tool(s) from 1 server(s)
```

The fixture saw `Authorization: Bearer <redacted>`,
`X-MCP-Readonly: true`, and the fixed `X-MCP-Tools` list on every request. The
fixture exposed four server tools, including `delete_repository` and
`merge_pull_request`; the gateway registered only the two read tools. The
fixture log and the gateway log contained no token value.

`hermes mcp test github` in the same container reported
`Authorization: ***` and four server-side tools, confirming the server surface
is wider than Hermes' registration filter.

On the Pi, a private scoped token read the configured repository's README
through the official read-only endpoint. The integrated native core image
discovered the same read tool with `hermes mcp test github`. The credential
and response stayed in the private check.

## Lights service

`python3 -m unittest discover -s mcp/lights/tests -p 'test_*.py'` passed 15
tests. They cover:

- byte-for-byte parity with the legacy Lotus and HappyLighting vectors,
  including scaled Happy brightness and the remembered colour;
- the legacy device validation limits (20 devices, canonical addresses, two
  protocols) and name selection;
- two successive writes through one resident fake client (one connect), a lost
  link recovered once on a new client, and an idle client released;
- partial batch results and controller reasons;
- the MCP bearer (401 without or with a wrong token), exactly two tools, the
  initialize result, a successful tool call and a tool-level error.

The built `clanka/lights:dev` image was also started alone:

```text
GET /healthz -> {"status": "ok", "enabled": true}
POST /mcp without bearer -> 401
POST /mcp with bearer -> tools: ['lights_list', 'lights_set']
```

The integrated arm64 service listed the Pi's configured controller inventory
through authenticated private MCP. This check ran without the system bus
mount. The two operations and reconnect were exercised with the fake client.

## Late-stream ducking

`go -C voice test -race ./...` and `go -C voice vet ./...` passed. New tests
show:

- a pulse event during a held duck applies 25% twice for two successive new
  inputs;
- the last release restores 100%, and an event after the release stays at
  100%;
- a restore cannot overtake an in-flight reapply: the op lock order ends at
  `[25 25 100]`;
- `pactl subscribe` line matching accepts only `Event 'new' on sink-input`.

The watcher is local to the voice bridge. The Hermes core never calls `pactl`
and never changes Spotify playback state; the Spotify plugin only starts the
stream that Pulse reports. No Soloist hardware playback was performed.

## Spotify plugin route

The official plugin was vendored at catalog revision
`f814c83d070944b376f16b20379867d64cef3d4b` (`version 2.2.1`) under
`core/plugins/spotify` with its license and tests. With the image network
disabled (`--network none`) and a synthetic home:

```text
plugins list: spotify  enabled  2.2.1  source: user
registry.get_tool_names_for_toolset("spotify"):
  ['spotify_albums', 'spotify_devices', 'spotify_library',
   'spotify_playback', 'spotify_playlists', 'spotify_queue', 'spotify_search']
```

The pinned runtime registers all seven tools in the CLI and API server
platforms. The owner completed the official plugin's PKCE login and the
integrated native voice API reported Spotify configured using the resulting
private grant. The receiver remained unpaired and did not appear in the
authorized device list. The existing receiver and its credentials stayed in
place. The container-safe login command is in
`docs/deploy.md#hermes-integrations-t-04`.

## Native ntfy delivery

The fixture `core/tests/fixtures/ntfy_fixture.py` ran on the private Docker
network only. The pinned image's own standalone sender (the cron / `hermes
send` path) published to it:

```text
$ hermes send --to ntfy --json "synthetic T-04 fixture delivery"
{"success": true, "platform": "ntfy", "chat_id": "clanka-fixture-topic",
 "message_id": "t04-fixture-message"}
```

The endpoint recorded:

```json
{"path": "/clanka-fixture-topic", "authorization": "Bearer <redacted>",
 "tags": "hermes-agent", "markdown": null,
 "body": "synthetic T-04 fixture delivery"}
```

The topic and server came from explicit `CLANKA_NTFY_*` opt-ins. The token
was read from the durable `.env` and redacted in the fixture log. A separate
cron check against a real disposable ntfy server also produced exactly one
matching event in the controlled subscriber's history. The deployment guide
documents adding the configured server and topic to an existing subscriber.

## Independent verification

An independent verifier rebuilt the staged code and repeated all four pinned
fixtures. Compose policy, deployment, staging, Go race and vet, and both
Python suites passed. The verifier used synthetic credentials and isolated
containers. The owner-authenticated Pi checks above were run separately.

## Remaining live acceptance

- Select Soloist and verify playback and late-sink-input duck/restore on the
  Pi's actual audio path. Remove the legacy callback during the eventual
  cutover once rollback no longer depends on it.
- Two real BLE operations through one process, then a disconnect/recovery
  check on the configured controller.
- Pi deployment and the existing audio acceptance window.
