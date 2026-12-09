# T-05 Hermes access and isolation verification

Local verification used the T-04 checkpoint `703fbcd` on Linux amd64, the
digest-pinned Hermes v1.0.0 core image, synthetic credentials and disposable
Docker projects. No Pi, tailnet production ACL, real credential or external
recipient was touched.

## Compose and runtime policy

| Check | Result |
| --- | --- |
| `bash scripts/check-compose.sh` | Passed for 12 services with zero warnings. |
| `bash scripts/tests/check_compose_test.sh` | 156 assertions passed, including 75 new core/hardening assertions: host bind, BlueZ socket/directory (short, block long-syntax, quoted/reordered/extra-field inline flow, and additional line-level `/run/dbus` mounts on `lights`) and Pulse mounts, extra/missing volumes, core volume driver/name/inline/merge overrides, extra/non-loopback publication, host networking/PID namespace, file-wide YAML merge keys (`<<:`), `extends`, `device_cgroup_rules`, a non-read-only root, a root user, extra network, non-internal sibling link, internal egress bridge, external network override, literal secret, quoted/single-line/multi-line flow foreign credential, file root inside the home, missing Webapp auth and a core credential on another service are all rejected. |
| `docker compose config -q` | Passed. |
| `make t05-test` | Built `clanka/core:dev` and passed the disposable access/isolation fixture. |
| `python3 -m unittest discover -s scripts/tests -p 'test_t05_access.py'` | 7 stdlib-only tests passed (verified with third-party YAML packages absent, matching CI `scripts-test`). |
| Deploy, voice staging, smoke and doctor suites | 154 deploy assertions, voice staging passed, 30 smoke assertions and 74 doctor tests. |

The resolved Compose project had exactly:

- volumes `hermes-home:/opt/data` and `hermes-workspace:/workspace`, both
  named volumes, with no host bind;
- networks `core-egress`, `core-search`, `core-voice` and `core-lights` only;
- host publications `127.0.0.1:<api>` → `8642` and
  `127.0.0.1:<webapp>` → `9120`;
- `user: 10000:10000`, `cap_drop: ALL`, `no-new-privileges:true`,
  `pids_limit: 256`, `init: true`, `read_only: true`, with no `cap_add`,
  `privileged`, `network_mode`, device or `volumes_from`.

The running container inspection matched the resolved input: two named volume
mounts, four project networks, loopback bindings, uid `10000`, `NoNewPrivs=1`,
no `/var/run/docker.sock`, `/run/dbus/system_bus_socket`, `/run/pulse`,
`/pulse-cookie` or `/exports`, and both `/opt/data` and `/workspace` present.

## Effective auth, provider and credential boundary

The fixture used synthetic values and printed only redacted results:

```text
t05-check: resolved Compose: two named volumes, four private networks, loopback ports, unprivileged read-only core
t05-check: running core: only the two named volumes, four core networks and loopback bindings
t05-check: runtime: no Docker socket, system bus, Pulse socket or host export path
t05-check: provider/search: OpenCode Go only, SearXNG only, no fallback, no integration registered
t05-check: credentials: durable .env is 0600 hermes-owned with only the core API and provider keys
t05-check: runtime env: no legacy assistant, provider, ntfy, Spotify, Monster or Pulse credential names
t05-check: auth: API 401/200 by bearer, Webapp credentials refused by the API, bearer does not bypass Webapp sign-in
t05-check: network denial: core cannot reach a service on an unrelated private network
t05-check: all access and isolation fixtures passed
```

The durable `config.yaml` pinned `model.provider: opencode-go`,
`model.default: deepseek-v4.1-flash`, every auxiliary task on the same
provider, `fallback_providers: []`, `web.search_backend: searxng`,
`keyless_fallback: false`, `keyless_rescue: false` and
`terminal.cwd: /workspace`. With no integration opt-in, `mcp_servers` and `platforms` were
absent and the durable `.env` held only `API_SERVER_KEY` and
`OPENCODE_GO_API_KEY`. The API returned `401` without the bearer, `200` with
it, and `401` when sent Webapp basic credentials. The Webapp reported
`auth_required: true` with the `basic` provider, presented its sign-in form,
was not bypassed by the API bearer, and did not contain the API key in its HTML.

## T-03 preservation

The checker now requires the three `HERMES_DASHBOARD_BASIC_AUTH_*` mappings, a
`CLANKA_CORE_WEBAPP_PUBLIC_URL` mapping and
`HERMES_DASHBOARD_FILES_ROOT=/workspace`. The runtime fixture confirmed the
exact public origin was saved as `webapp.public_url`. This preserves the T-03
HTTPS sign-in, WebSocket origin/ticket behavior and the workspace-rooted Files
panel; the durable home remains outside the file boundary. No core config,
entrypoint or Webapp code changed.

## Tailnet policy fixture

`deploy/tailscale/hermes-core.hujson` grants `tcp:8443` (Webapp) and optionally
`tcp:8444` (external API) only to the owner, with owner-accept and non-owner
deny tests. The static suite checks the owner-only grant, both ports, the
non-owner denial, no wildcard, no Funnel key and the operator runbook coverage.
The fragment is a template: the placeholders must be replaced and the complete
merged policy validated in the Tailscale admin editor.

## Independent verification

Fresh independent verification returned `PASS+NOTES`:

- Reproduced `scripts/check-compose.sh` (12 services, 0 warnings), `scripts/tests/check_compose_test.sh` (156/156), `docker compose config -q`, `make t05-test` (all 8 runtime checks), and `scripts/tests` Python discovery (70/70 with `yaml` and `ruamel` blocked).
- Verified adversarial temp Compose fixtures outside the repo against all inline/multi-line flow `/run/dbus` variants and widened `lights` mounts.
- Non-blocking pre-existing note: D-Bus mount counting on already-allowed services (`assistant`/`lights`) counts lines rather than occurrences within a single flow line (`core` rejects any D-Bus mention regardless of line count).

## Remaining operator and Pi checks

The following are deliberately not claimed by this local ticket and belong to
the owner/orchestrator:

- Merge and validate the live Tailscale policy, retain the revision and passing
  test output.
- Prove the owner Webapp sign-in and API bearer from the real devices; prove a
  non-owner identity or tagged device is denied on 8443 and 8444.
- Confirm `tailscale serve status` contains only the intended routes,
  `tailscale funnel status` shows no Funnel route, and the Pi's LAN IP does not
  answer on 9120 or 8642.
- Run a real credential backup/restore drill with the owner's encrypted key and
  storage, and rotate any credential after exposure.
- Pi acceptance and the existing legacy audio owner remain T-06.

The local checks relied on Compose and the pinned image for isolation; the live
tailnet owner/denial policy is operator-owned and remains unproven here.
