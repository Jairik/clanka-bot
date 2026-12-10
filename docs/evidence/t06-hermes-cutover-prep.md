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
| `go -C voice test -race -count=1 ./...` | Passed: all 13 voice packages (0 failures), including `internal/busy`, lineage recovery, barge-in capture decoupling, early-SSE fallback, and ducker retry. |
| `go -C voice vet ./...` & `-tags integration ./tests/integration` | Passed with no output. |
| `bash scripts/check-compose.sh` | `check: OK (12 service(s), 0 warning(s))`. |
| `shellcheck -S warning` on 8 scripts incl. `scripts/lib/dotenv.sh` & `t06_rehearsal_test.sh` | Passed (exit 0; pre-existing `SC2337` warnings resolved). |
| `bash scripts/tests/check_compose_test.sh` | 167 passed, 0 failed (enforces zero host ports on `voice` and explicit container-loopback `VOICE_BUSY_ADDR`). |
| `bash scripts/tests/smoke_test.sh` | 66 passed, 0 failed (shared Compose-compatible `scripts/lib/dotenv.sh` parser with `$$` escaping and process-env precedence). |
| `bash scripts/tests/deploy_test.sh` | 303 passed, 0 failed (same-service and cross-service foreign audio-owner refusal before any stop or `up`, strict `sha256:` `.Image` validation and fail-closed recovery-override propagation, legacy-to-legacy preexisting `assistant` reconciliation by immutable `.Image` ID, auto-carried `lights` profile for compatible targets and abort recovery, `docker-compose.voice.yml` overlay preservation/drop, silent legacy smoke skip refusal, `--remove-orphans=false` under `COMPOSE_REMOVE_ORPHANS=1`, exited-service health failure, SHA-only rollback). |
| `bash scripts/tests/deploy_watch_test.sh` | 175 passed, 0 failed (probes running `voice` container's effective `VOICE_BUSY_ADDR` via `docker inspect` + `docker exec`, matches Compose unset-vs-empty port semantics, falls back to legacy `:8080/busy`, shared `.env` parser). |
| `bash scripts/tests/doctor_test.sh` | All 115 tests passed (shared `.env` parser, unreadable Funnel warning, per-stanza `8443 -> 9120` Serve matching). |
| `bash scripts/tests/backup_test.sh` | 147 passed, 0 failed (unique `mktemp` staging, refusal on leftover `.clanka-prev.*`, RW-only backup writer inspection allowing `:ro` readers even without `--no-stop`, paused-container guard on both backup and restore, restore refusing all mounts, deploy flock, generation-aware ownership). |
| `bash scripts/tests/voice_staging_test.sh` | Voice staging handoff, rollback, and failure checks passed. |
| `bash scripts/tests/prune_images_test.sh` | 123 passed, 0 failed. |
| `bash scripts/tests/check_dockerignore_test.sh` | 48 passed, 0 failed, 0 skipped. |
| `python3 -m unittest discover -s scripts/tests -p 'test_*.py' -v` | 84 tests passed (both with and without `yaml`/`ruamel` blocked, including 22-key live `docker compose config --environment` parity in `test_dotenv.py`). |
| `python3 -m unittest discover -s core/tests -p 'test_*.py' -v` | 17 tests passed, including pinned `dotenv_values` + Hermes loader round-trip inside `clanka/core:dev` (not skipped). |
| `python3 -m unittest discover -s mcp/lights/tests -p 'test_*.py' -v` | 18 tests passed (serialized BLE color/brightness, JSON-RPC 2.0 version check, idle-disconnect cancellation). |
| `docker compose config -q` & `docker-compose.voice.yml` overlay | Passed with no output (CI validates both). |
| `make t05-test` | Passed all eight disposable access/isolation checks. |
| `make t06-rehearsal` | Passed the full disposable smoke/backup/restore/rollback rehearsal with zero leaked Docker resources. |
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
`scripts/deploy-watch.sh`. Because both voice networks (`voice-models`,
`core-voice`) are `internal: true`, Docker cannot publish host ports on `voice`;
Compose sets `VOICE_BUSY_ADDR: "127.0.0.1:${CLANKA_VOICE_BUSY_PORT:-8789}"`
with zero host `ports:`, and `/mcp` remains on `:8788` on the private
`core-voice` network. The checker rejects any host `ports:` on `voice` and any
non-loopback `VOICE_BUSY_ADDR`.

Unset `DEPLOY_WATCH_BUSY_URL` probes a running `voice` container's loopback
`/busy` endpoint via `docker exec` first and falls back to the legacy assistant
only when no running `voice` container answers. Explicit empty still disables
the wait, and an explicit URL still overrides both.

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
t06-rehearsal: corrupt restore failed before modifying existing hermes-home data
t06-rehearsal: voice container serves container-loopback /busy via docker exec with zero host ports on internal networks
t06-rehearsal: real cross-generation rollback abort auto-detected voice overlay, refused silent smoke skip, survived COMPOSE_REMOVE_ORPHANS=1, stopped assistant, restored wakeword with immutable .Image ID despite moved tag, recovered voice, and left neighboring project untouched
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
4. Attempting to restore a corrupt archive failed before modifying the existing
   `hermes-home` marker.
5. The real `clanka/voice:dev` image started on the internal-only Compose
   networks with zero host `PortBindings` and answered `{"busy":false,"reasons":[]}`
   on container-loopback `127.0.0.1:8789/busy` via `docker exec`.

Every container, network, volume and rehearsal image was removed on exit. The
default Compose project, real named volumes, the Pi and the tailnet were never
touched.

## Independent verification

- Stage A round 1 returned `PASS+NOTES`; partial interrogation (before Codex
  usage limit) surfaced four concrete defects: `voice` host ports on
  internal-only networks, non-atomic restore + legacy SQLite stop/start,
  inline `.env` comments in `smoke.sh`, and `doctor.sh` Funnel error / Serve
  stanza matching.
- Round 2 caught a leaked rehearsal `voice` container (cleanup missing
  `--profile '*'`) and `volumes: !reset` dropping `voice-state:/data`; both
  were fixed (`--profile '*'` + `volumes: !override` + `/data` mount assertion).
- Round 3 returned `PASS+NOTES` at `1a03fc731b1dad918b83be0ea545477c1663831e`.
- **Two interrogation passes (`codex/gpt-6.2-sol@high`)** at `1a03fc7` proved 14
  concrete defects across two disjoint scopes:
  - Pass 1 (runtime, sessions & audio): compression session rotation rejected as
    foreign on recovery; barge-in dropping the replacement utterance while stop
    confirmation waited; early SSE close dropping completed `output`; transient
    Pulse restore leaving music stuck ducked; `/busy` reporting idle before
    `BeginCapture()`; concurrent BLE brightness overwriting color (plus JSON-RPC
    version check and idle-disconnect cancellation); literal `${...}` credential
    expansion in `core/provision.py`.
  - Pass 2 (isolation, backup & rollback): non-atomic restore losing data on
    mid-move failure and leaving stale files; cross-project live volume writer,
    missing deploy flock, and fail-open `ps` in `backup.sh`; `10000:10000`
    ownership breaking legacy `assistant-data` restore; inconsistent rollback /
    Make audio-owner handoff; `deploy.sh` health loop omitting exited services;
    rollback mutating `key-*` tags with current `.env` keys; `.env` parsing
    disagreements across `smoke.sh`, `doctor.sh`, and `deploy-watch.sh`.
- All 14 defects were fixed with regression tests in two disjoint worker passes,
  reproduced locally, verified (`PASS+NOTES`), and committed at `72797a5`.
- **Final independent review round 1 (`codex/gpt-6.2-sol@high`)** at `72797a5`
  returned `CHANGES_REQUESTED` with 7 concrete defects plus 1 doc note:
  interrupted-restore PID-1 `.clanka-prev.$$` collision, `--include-legacy`
  aborting on Pocket TTS's `:ro` mount (and `--no-stop` bypassing RW checks),
  rollback stopping staged audio owners before profile/image validation without
  restarting them on abort, silent VAD peer wedging on `*bufio.Reader` without
  `net.Conn` deadlines, post-earcon speech clipping during slow STT/VAD open,
  `dotenv.sh` `$$` escaping and process-env precedence divergence from Compose,
  stuck duck without background retry, and `OUT=` vs `--out` in the credentials
  runbook.
- All 7 defects + the doc note were fixed in two disjoint worktree passes,
  reproduced locally (plus fixing the `t06_rehearsal_test.sh` `SC2337` pipe
  race and `docker rm -fv` anonymous-volume cleanup), independently verified
  `PASS+NOTES` (`final-review-fixes-verifier-1`), and committed at `7b391d6`.
- **Final independent review round 6 (`codex/gpt-6.2-sol@high`)** at `de5b7b5`
  confirmed `lights`/profile unit coverage and the live rehearsal fixed, and
  raised 4 final rollback items in `scripts/deploy.sh` plus a `StartedAt`
  immutability check in `t06_rehearsal_test.sh`: refusing foreign same-service
  audio owners (e.g. foreign `voice` during voice rollback) in
  `refuse_foreign_audio_owners`/`ensure_one_audio_owner`, strict `sha256:`
  `.Image` validation plus fail-closed propagation when recovery-override
  creation/write fails (never launching unpinned mutable tags), capturing and
  reconciling a preexisting `assistant` by immutable `.Image` ID on
  legacy-to-legacy rollback abort, and auto-carrying a running `lights` profile
  into compatible targets and abort recovery. All 4 fixes, `deploy_test.sh`
  (303/303), and live `make t06-rehearsal` (with `StartedAt` immutability and
  strictly zero Docker diff) were implemented and verified.
- **Final independent review round 7 (`codex/gpt-6.2-sol@high`)** at `a4cb7a3`
  confirmed foreign audio-owner checks and Round-6 test notes, and identified 3
  remaining rollback edge cases in `scripts/deploy.sh`: requiring full 64-hex
  `sha256:` pins for every service passed to recovery `up` (no partial
  overrides, preserving originally stopped services, propagating override/env
  failures), including `embed` in the legacy dependency recovery inventory and
  health check before reconciling `assistant`, and resolving effective Compose
  profiles (including `.env`) so auto-detected `lights` preserves unrelated
  profiles (`spotify`) and legacy targets selecting `assistant` explicitly
  strip `lights` (exporting `COMPOSE_PROFILES` even when empty so `.env` cannot
  re-enable `lights`). All 3 fixes and unit + live rehearsal tests were
  implemented and verified.
- **Final independent review round 8 (`codex/gpt-6.2-sol@high`)** at `521bec2`
  confirmed legacy `embed` recovery and full SHA-256 pin enforcement, and
  flagged 2 final edge cases in `scripts/deploy.sh`: recording originally
  stopped `lights` (and `voice`) in `ROLLBACK_ORIGINAL_STOPPED_DEPS` so abort
  stops it if provisional `up` started it, and trimming whitespace around
  comma-separated `COMPOSE_PROFILES` entries (e.g. `"spotify, lights"`) in the
  profile helpers and `enable_receiver`. Both fixes and regression tests were
  implemented and verified.
- **Final independent review round 9 (`codex/gpt-6.2-sol@high`)** at `77a65f9`
  confirmed stopped `lights`/`voice` cleanup and single-line profile trimming,
  and caught 2 final root-cause gaps: multiline `COMPOSE_PROFILES` values
  (handled by reading full multiline values from `docker compose config
  --environment` and `.env`, splitting across newlines before trimming in all
  profile helpers and `enable_receiver`), and dynamically inventorying every
  service across all profiles (plus target-only services before provisional
  `up`) so services such as `dashboard-web` and `soloist` preserve both
  original running state and pinned immutable `.Image` IDs across rollback
  abort. Both fixes and unit + parity tests were implemented and verified.
- **Final independent review round 10 (`codex/gpt-6.2-sol@high`)** at `294e0a8`
  verified multiline shell/`.env` profile helpers and full 12-service source
  scanning, and flagged 2 final edge cases in `scripts/deploy.sh`: resolving
  effective `COMPOSE_PROFILES` through structured Compose JSON interpolation
  (`docker compose --project-directory "$ROOT" -f - config --format json`) so
  unrelated multiline variables containing `COMPOSE_PROFILES=` cannot shadow the
  real value, and refusing rollback before stopping containers or running
  provisional `up` when a target-only service absent from the source Compose
  configuration is already running. Both fixes and unit + live Compose tests
  were implemented and verified.
- **Final independent review round 11 (`codex/gpt-6.2-sol@high`)** at `9e6e9b6`
  confirmed multiline `Z_NOTE` immunity and running/stopped `dashboard-web`
  handling, and identified 3 final edge cases in `scripts/deploy.sh`: resolving
  the effective Compose project directory from the first file in `COMPOSE_FILE`
  before running the structured JSON probe (so subdirectory `COMPOSE_FILE`
  `.env` files are honored by both rollback and `enable_receiver`), using fixed
  literal `grep -qxF --` for target-only service checks (so regex metacharacters
  like `.` cannot wildcard-match), and capturing the implicit default Compose
  override file (`docker-compose.override.yml` / `compose.override.yaml`) when
  `COMPOSE_FILE` is unset so abort recovery preserves it ahead of the generated
  image-pin override. All 3 fixes and regression tests were implemented and
  verified.
- **Final independent review round 12 (`codex/gpt-6.2-sol@high`)** at `a1001f5`
  confirmed exact-name target-only refusal and identified three rollback
  gaps. The profile probe preserves a root `.env` value, including an explicit
  empty value, and consults the effective Compose files for a subdirectory
  fallback. Recovery preserves `COMPOSE_FILE` and its separator from `.env`
  and follows Compose 5.8.1's implicit `compose.override.yml` precedence.
  Dotted service names such as `tool.adapter` use captured immutable image IDs
  without exporting invalid Bash variable names. The deploy suite passed all
  414 assertions, including real Compose fixtures for root, subdirectory, and
  explicit-empty profile values.
  Independent verification at `b136ac1` passed the deploy suite, 11 real
  Compose configuration checks, and the disposable rehearsal with unchanged
  Docker inventories.
- **Final independent review round 13 (`codex/gpt-6.2-sol@high`)** at `b136ac1`
  confirmed profile precedence, implicit override order, dotted-service image
  pins, and the exact-name target-only guard. It reproduced abort recovery
  splitting the generated override when the configured separator was `-`,
  and splitting a path containing `:` when the separator was `::`. The fix
  retains individual paths in arrays, splits the input on the complete
  separator, and exports a collision-free separator for recovery so Compose
  retains its native dotenv lookup. The real Compose regression verifies the
  source dotenv value, source override, and immutable image pin together.
  Independent verification at `6bff87e` returned `PASS+NOTES`. It passed all
  420 deploy assertions twice, reproduced both original failures, verified
  72 real Compose checks and 13 extra path-collision checks, and passed the
  disposable rehearsal with unchanged Docker inventories. The real Compose
  regression runs when Compose is available.

## Remaining gates for T-06b

- The controlled Pi deploy and the production service-health/end-to-end smoke.
- Hands-on microphone/speaker ownership, real TTS playback and the audio
  ordering proof on the Pi.
- Live tailnet Serve/Funnel policy changes and external owner/denial checks.
- Real GitHub, Spotify, lights and ntfy credentials and recipients.
- Deletion of the legacy services, `assistant/`, `embed/`, `dashboard-web`,
  `hermes/`, legacy wake models, `demo/`, spikes and archive ADRs 0001–0008,
  with the ordered deletion sequence last.
