# T-06 Hermes cutover preparation (Stage A) evidence

Local verification used the T-05 checkpoint `374a5123538696a8e4123a4839dd2cacde20ffa4`
on Linux amd64, the digest-pinned `clanka/core:dev` image, synthetic
credentials and disposable Docker projects. No Pi, tailnet production ACL,
hardware audio, real credential, external recipient or legacy production volume
was touched.

Stage A is non-destructive: `assistant/`, `embed/`, `dashboard-web`, `hermes/`,
the legacy wake models, `demo/`, ADRs 0001–0008, legacy services, rollback
compatibility and the `assistant-data`, `assistant-voices`, `assistant-samples`
volume definitions remain in place.

## Checks

| Check | Result |
| --- | --- |
| `go -C voice test -race ./...` | Passed: all 12 voice packages with tests, including the new `internal/busy` package. |
| `go -C voice vet ./...` | Passed with no output. |
| `bash scripts/check-compose.sh` | `check: OK (12 service(s), 0 warning(s))`. |
| `bash scripts/tests/check_compose_test.sh` | 166 passed, 0 failed (adds the voice loopback busy/MCP publication rules). |
| `bash scripts/tests/smoke_test.sh` | 55 passed, 0 failed. |
| `bash scripts/tests/deploy_test.sh` | 152 passed, 0 failed. |
| `bash scripts/tests/deploy_watch_test.sh` | 162 passed, 0 failed (adds the voice-first busy probe chain). |
| `bash scripts/tests/doctor_test.sh` | All 109 tests passed. |
| `bash scripts/tests/backup_test.sh` | 68 passed, 0 failed. |
| `bash scripts/tests/voice_staging_test.sh` | Voice staging handoff, rollback, and failure checks passed. |
| `bash scripts/tests/prune_images_test.sh` | 123 passed, 0 failed. |
| `bash scripts/tests/check_dockerignore_test.sh` | 48 passed, 0 failed, 0 skipped. |
| `python3 -m unittest discover -s scripts/tests -p 'test_*.py' -v` | 70 tests passed. |
| `python3 -m unittest discover -s core/tests -p 'test_*.py' -v` | 14 tests passed. |
| `python3 -m unittest discover -s mcp/lights/tests -p 'test_*.py' -v` | 15 tests passed. |
| `python3 -m unittest discover -s scripts/tests -p 'test_t05_access.py' -v` | 7 tests passed. |
| `test_t05_access.py` with `yaml` and `ruamel` imports blocked | 7 tests passed; no third-party YAML dependency. |
| `docker compose config -q` | Passed with no output. |
| `make test` | Passed; 114 TTS/STT pytest cases and every shell/Python suite above. |
| `make t05-test` | Passed all eight disposable access/isolation checks. |
| `make t06-rehearsal` | Passed the full disposable smoke/backup/restore/rollback rehearsal. |
| `git diff --check` | Passed (exit 0). |

`make test` needs the same test-only Python packages CI installs
(`wyoming==1.11.0`, `numpy`, `pytest`, `ruamel.yaml==0.18.6`); the host Python
lacked them, so the local run used an isolated venv. The `scripts/tests`
suites themselves remain stdlib-only, and `test_t05_access.py` was re-run with
third-party YAML imports blocked.

## Replaced smoke and backup routes

`scripts/smoke.sh` now requires `CLANKA_CORE_API_KEY` and never treats an empty
legacy `ASSISTANT_DASHBOARD_OWNER` as a silent pass. It reads the core API and
Webapp ports plus the Webapp auth triad from the environment or
`SMOKE_ENV_FILE`, passes the bearer through a temporary mode-0600 header file,
and checks:

- `GET /health` → 200;
- `GET /v1/models` without a bearer → 401;
- `GET /v1/models` with the bearer → 200 and a non-empty `data` list;
- `GET /api/status` → 200, `auth_required == true`, `"basic"` in
  `auth_providers` when the triad is configured or `SMOKE_REQUIRE_WEBAPP=1`.

The `Makefile` `backup` target now invokes `scripts/backup.sh` instead of the
removed Dashboard `/api/ui/backup` curl. The script stops/restarts `core`
around a read-only volume snapshot, writes a mode-0600 archive, verifies it
lists cleanly, supports `--include-legacy` read-only snapshots, and restores
with uid/gid `10000:10000` and `/data/.env` mode 0600.

## Voice busy probe

`voice/internal/busy` serves `GET /busy` with `{"busy": bool, "reasons": [...]}`
using `speaking`, `listening`, `reply` and `music`, matching the parser in
`scripts/deploy-watch.sh`. Compose sets `VOICE_BUSY_ADDR: ":8789"` and publishes
only `127.0.0.1:${CLANKA_VOICE_BUSY_PORT:-8789}:8789`; `/mcp` remains on
`:8788` on the private `core-voice` network. The checker rejects `0.0.0.0`, a
bare port, the MCP port and extra voice publications.

Unset `DEPLOY_WATCH_BUSY_URL` probes the voice bridge first and falls back to
the legacy assistant only when the voice probe is unreachable. Explicit empty
still disables the wait, and an explicit URL still overrides both.

## Disposable T-06 rehearsal

`make t06-rehearsal` ran `scripts/tests/t06_rehearsal_test.sh` in a fresh
project with synthetic credentials, random loopback ports and disposable
volumes. Sanitized success lines:

```text
t06-rehearsal: core started with a 0600 hermes-owned durable .env
t06-rehearsal: smoke passed end-to-end against the running core
t06-rehearsal: smoke failed with a bad API key
t06-rehearsal: smoke failed with a missing API key
t06-rehearsal: smoke failed against a stopped core
t06-rehearsal: backup wrote a 0600 archive that lists the marker
t06-rehearsal: restore completed into a freshly created hermes-home
t06-rehearsal: restored hermes-home has the marker and a 0600 hermes-owned .env
t06-rehearsal: smoke passed after the restore
t06-rehearsal: a read-only mount sees the synthetic assistant-voices state
t06-rehearsal: legacy volumes were snapshotted read-only
t06-rehearsal: legacy volumes are byte-identical after the backup
t06-rehearsal: core is running the <synthetic-revision-A> revision image
t06-rehearsal: core is running the <synthetic-revision-B> revision image
t06-rehearsal: core is running the <synthetic-revision-A> revision image
t06-rehearsal: two-revision rollback switched A -> B -> A with --no-build
t06-rehearsal: the rollback left every legacy volume untouched
t06-rehearsal: smoke passed after the rollback
t06-rehearsal: all disposable T-06 rehearsal checks passed
```

The rehearsal proved, in order:

1. The real core passed `scripts/smoke.sh` end-to-end and failed with a bad
   key, a missing key and a stopped container.
2. A marker and the durable `.env` were backed up, the disposable
   `hermes-home` was removed, restore recreated it, and the marker, the mode
   `0600` / `10000:10000` `.env`, and smoke all passed after restart.
3. Synthetic `assistant-data`, `assistant-voices` and `assistant-samples`
   volumes were readable through a read-only mount, were byte-identical after
   the read-only legacy backup, and stayed byte-identical across two local
   SHA-tagged `core` revisions switched with `--no-build` (A → B → A) while
   `hermes-home` kept its marker.

Every container, network, volume and rehearsal image was removed on exit. The
default Compose project, real named volumes, the Pi and the tailnet were never
touched.

## Independent verification

Fresh independent verification returned `PASS+NOTES`:

- Reproduced all Go (`voice` 12 packages + vet), Compose (`check-compose.sh` 12 services, `check_compose_test.sh` 166/166), shell (`smoke_test` 55/55, `deploy_test` 152/152, `deploy_watch_test` 162/162, `doctor_test` 109/109, `backup_test` 68/68, `voice_staging`, `prune_images` 123/123), Python (`scripts/tests` 70/70 with `yaml`/`ruamel` blocked, `core/tests` 14/14, `mcp/lights/tests` 15/15), `make test`, `make t05-test`, and `make t06-rehearsal` checks with zero blocking defects and clean shellcheck/tree state.
- Non-blocking notes recorded for follow-up before T-06b: `backup.sh --include-legacy` does not stop a running legacy `assistant` before snapshotting `assistant-data` (SQLite tear risk); `core_running` only checks `running` (not `restarting`); restore is overlay-only (non-atomic); `core_image()` includes a test-stub guard string; `smoke.sh` verifies health/auth/models only (end-to-end model + SearXNG turn stays in T-06b).

## Remaining gates for T-06b

- The controlled Pi deploy and the production service-health/end-to-end smoke.
- Hands-on microphone/speaker ownership, real TTS playback and the audio
  ordering proof on the Pi.
- Live tailnet Serve/Funnel policy changes and external owner/denial checks.
- Real GitHub, Spotify, lights and ntfy credentials and recipients.
- Deletion of the legacy services, `assistant/`, `embed/`, `dashboard-web`,
  `hermes/`, legacy wake models, `demo/`, spikes and archive ADRs 0001–0008,
  with the ordered deletion sequence last.
