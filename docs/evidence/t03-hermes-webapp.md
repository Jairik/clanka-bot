# T-03 stock Webapp verification

## Local reverse proxy

An isolated nginx proxy forwarded `/` and `/api/ws` to the pinned stock
Webapp. With a mismatched loopback origin and no matching `webapp.public_url`,
sign-in succeeded and the WebSocket was refused. A matching public URL let
the client receive `gateway.ready` and continue the API-owned transcript.
The browser used only the stock sign-in credentials. The API bearer was
absent from the page HTML.

The integrated image saved the configured origin on a fresh home and retained
it across replacement with an empty environment value. An existing display
setting survived. A malformed origin kept the Webapp listener off while the
core API stayed healthy. Compose policy, deploy tests and shell syntax passed.

Independent verification passed local sign-in, API auth separation, mixed
API and Webapp turns, workspace reads, durable-home denial, and origin
provisioning. The verifier observed that a wrong loopback port was refused
and that a wildcard bind could accept another hostname with an authenticated
socket ticket. Tailnet policy, Webapp sign-in, and socket tickets protect
access to the staged route.

## Pi Webapp smoke

The pinned arm64 core ran in a disposable container with fresh storage and
synthetic Webapp credentials. A temporary Tailscale Serve HTTPS listener on a
separate port forwarded only the loopback Webapp. Funnel was off. The existing
HTTPS listener and legacy audio owner stayed in service.

- An unauthenticated HTTPS request received the Webapp sign-in redirect. The
  stock form accepted the fixture credentials and loaded the application.
- A separate request to the loopback OpenAI-compatible API returned `401`
  without its bearer and `200` with it. The browser signed in and chatted
  using the Webapp credentials alone. The Webapp listener returned its HTML
  shell for `/v1/models`.
- The Webapp sidebar listed the API-owned chat. Its reply recalled the first
  API marker and added a browser marker. A later API run recalled both on the
  same transcript. Exactly one user row per admission was present.
- During an API run, the same Webapp chat showed one queued browser input.
  Targeting the API run for cancellation left one browser prompt and one
  browser reply on the transcript.
- The signed-in browser opened the stock Skills, Actions and Routines views.
  A future, local-only fixture job appeared under Scheduled routines.
- The rebuilt arm64 image with an explicit `webapp.public_url` passed stock
  sign-in and a second two-way transcript check. Process inspection found one
  gateway and zero standalone Dashboard processes.

The verification host had Tailscale DNS acceptance disabled. A browser-only
hostname mapping used the node's existing tailnet address and retained TLS
certificate validation. The host's DNS setting and tailnet policy were left
as configured.

The API turns used the voice bridge's run protocol with synthetic text. The
physical wake, capture and playback check remains deferred.

## Workspace boundary

The Webapp's stock Files panel rejected `/workspace` when Hermes defaulted the
browser file boundary to its persistent home. The Compose service sets
`HERMES_DASHBOARD_FILES_ROOT=/workspace` to match the separate workspace volume.
With this setting, the stock Files panel listed and opened a synthetic text
file in `/workspace`. An authenticated request for the Hermes home listing
returned HTTP `403`.

The temporary Serve target and its disposable core and volumes were removed
after the smoke. The existing HTTPS listener remained configured.
