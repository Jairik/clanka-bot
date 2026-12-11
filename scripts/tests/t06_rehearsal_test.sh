#!/usr/bin/env bash
# Disposable T-06 rehearsal: smoke, backup/restore and a two-revision rollback.
#
# Requires Docker and the local core image:
#
#   make t06-rehearsal
#   CORE_IMAGE=clanka/core:dev bash scripts/tests/t06_rehearsal_test.sh
#
# Everything runs in a fresh Compose project with synthetic credentials, random
# loopback ports and disposable volumes. It never touches the Pi, the tailnet,
# real credentials, the default Compose project or a real named volume. Every
# container, network, volume and rehearsal image is removed on exit.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE="${CORE_IMAGE:-clanka/core:dev}"
VOICE_IMAGE="${VOICE_IMAGE:-clanka/voice:dev}"
PROJECT="t06-rehearsal-$$-$RANDOM"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/t06-rehearsal.XXXXXX")"
COMPOSE=()
RO_READER=""

API_KEY="t06-core-api-key-$$-$RANDOM"
PROVIDER_KEY="t06-provider-key-$$-$RANDOM"
WEB_USER="owner"
WEB_PASS="t06-webapp-pass-$$-$RANDOM"
WEB_SECRET="t06-webapp-secret-$$-$RANDOM"
PUBLIC_URL="https://pi.example.ts.net:8443"
new_revision() {
	local rev
	while :; do
		rev="$(python3 -c 'import secrets; print(secrets.token_hex(6))')"
		if ! docker image inspect "clanka/core:$rev" >/dev/null 2>&1; then
			printf '%s\n' "$rev"
			return 0
		fi
	done
}
REV_A="$(new_revision)"
REV_B="$(new_revision)"

free_port() {
	python3 - <<'PY'
import socket
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
print(sock.getsockname()[1])
sock.close()
PY
}

API_PORT="$(free_port)"
WEB_PORT="$(free_port)"

compose() {
	"${COMPOSE[@]}" "$@"
}

pass() { printf 't06-rehearsal: %s\n' "$*"; }

fail() {
	printf 't06-rehearsal: FAIL: %s\n' "$*" >&2
	exit 1
}

cleanup() {
	if [[ -n "${RO_READER:-}" ]]; then
		docker rm -fv "$RO_READER" >/dev/null 2>&1 || true
	fi
	if [[ -n "${XGEN_REPO:-}" && -d "${XGEN_REPO:-}" && -n "${XGEN_PROJECT:-}" ]]; then
		docker compose --project-name "$XGEN_PROJECT" -f "$XGEN_REPO/docker-compose.yml" \
			--profile '*' down --remove-orphans -v >/dev/null 2>&1 || true
		if [[ -f "$XGEN_REPO/docker-compose.voice.yml" ]]; then
			docker compose --project-name "$XGEN_PROJECT" -f "$XGEN_REPO/docker-compose.yml" \
				-f "$XGEN_REPO/docker-compose.voice.yml" --profile '*' down --remove-orphans -v >/dev/null 2>&1 || true
		fi
	fi
	if [[ -n "${XGEN_FOREIGN_DIR:-}" && -d "${XGEN_FOREIGN_DIR:-}" && -n "${XGEN_FOREIGN_PROJECT:-}" ]]; then
		docker compose --project-name "$XGEN_FOREIGN_PROJECT" -f "$XGEN_FOREIGN_DIR/docker-compose.yml" \
			--profile '*' down --remove-orphans -v >/dev/null 2>&1 || true
	fi
	compose --profile '*' down --remove-orphans >/dev/null 2>&1 || true
	docker volume rm "${PROJECT}_hermes-home" "${PROJECT}_hermes-workspace" \
		"${PROJECT}_assistant-data" "${PROJECT}_assistant-voices" \
		"${PROJECT}_assistant-samples" "${PROJECT}_voice-state" >/dev/null 2>&1 || true
	docker image rm "clanka/core:$REV_A" "clanka/core:$REV_B" \
		${XGEN_LEGACY_SHA:+"clanka/assistant:$XGEN_LEGACY_SHA" "clanka/wakeword:$XGEN_LEGACY_SHA"} \
		${XGEN_DEV_TAG:+"clanka/wakeword:$XGEN_DEV_TAG" "clanka/voice:$XGEN_DEV_TAG"} \
		>/dev/null 2>&1 || true
	rm -rf "$WORK"
}
trap cleanup EXIT

# Keep the shell's real environment out of the disposable project.
unset CLANKA_CORE_API_KEY OPENCODE_GO_API_KEY VOICE_MCP_TOKEN LIGHTS_MCP_TOKEN \
	CLANKA_GITHUB_MCP_ENABLED CLANKA_GITHUB_MCP_TOKEN CLANKA_LIGHTS_ENABLED \
	CLANKA_SPOTIFY_ENABLED CLANKA_SPOTIFY_CLIENT_ID CLANKA_SPOTIFY_REDIRECT_URI \
	CLANKA_SPOTIFY_DEVICE_NAME CLANKA_NTFY_ENABLED CLANKA_NTFY_TOPIC \
	CLANKA_NTFY_SERVER_URL CLANKA_NTFY_TOKEN CLANKA_NTFY_PUBLISH_TOPIC \
	CLANKA_NTFY_ALLOWED_USERS CLANKA_NTFY_HOME_CHANNEL CLANKA_NTFY_MARKDOWN \
	CLANKA_CORE_WEBAPP_USERNAME CLANKA_CORE_WEBAPP_PASSWORD \
	CLANKA_CORE_WEBAPP_SECRET CLANKA_CORE_WEBAPP_PUBLIC_URL \
	CLANKA_CORE_API_PORT CLANKA_CORE_WEBAPP_PORT CLANKA_VOICE_BUSY_PORT \
	COMPOSE_PROFILES TZ GIT_SHA CLANKA_TAG_CORE 2>/dev/null || true

docker image inspect "$IMAGE" >/dev/null 2>&1 ||
	fail "missing $IMAGE; run: make t06-rehearsal"
docker image inspect "$VOICE_IMAGE" >/dev/null 2>&1 ||
	fail "missing $VOICE_IMAGE; run: make t06-rehearsal"

cat >"$WORK/compose.env" <<EOF
GIT_SHA=dev
CLANKA_TAG_CORE=dev
COMPOSE_PROFILES=
CLANKA_CORE_API_KEY=$API_KEY
OPENCODE_GO_API_KEY=$PROVIDER_KEY
CLANKA_CORE_WEBAPP_USERNAME=$WEB_USER
CLANKA_CORE_WEBAPP_PASSWORD=$WEB_PASS
CLANKA_CORE_WEBAPP_SECRET=$WEB_SECRET
CLANKA_CORE_WEBAPP_PUBLIC_URL=$PUBLIC_URL
CLANKA_CORE_API_PORT=$API_PORT
CLANKA_CORE_WEBAPP_PORT=$WEB_PORT
EOF

COMPOSE=(docker compose --project-name "$PROJECT" --project-directory "$ROOT" \
	--env-file "$WORK/compose.env" -f "$ROOT/docker-compose.yml")
export COMPOSE_FILE="$ROOT/docker-compose.yml"

wait_core() {
	local cid
	for _ in $(seq 1 120); do
		if curl -fsS --max-time 2 "http://127.0.0.1:$API_PORT/health" >/dev/null 2>&1 &&
			curl -fsS --max-time 2 "http://127.0.0.1:$WEB_PORT/api/status" >/dev/null 2>&1; then
			return 0
		fi
		cid="$(compose ps -q core 2>/dev/null || true)"
		if [[ -n "$cid" ]] && [[ "$(docker inspect -f '{{.State.Running}}' "$cid" 2>/dev/null || true)" != "true" ]]; then
			docker logs --tail 40 "$cid" >&2 || true
			return 1
		fi
		sleep 2
	done
	cid="$(compose ps -q core 2>/dev/null || true)"
	[[ -n "$cid" ]] && docker logs --tail 80 "$cid" >&2 || true
	return 1
}

start_core() {
	local rev=${1:-dev}
	CLANKA_TAG_CORE="$rev" compose up -d --no-build core >/dev/null ||
		fail "docker compose up core failed (revision $rev)"
	wait_core || fail "core did not become healthy (revision $rev)"
}

core_cid() {
	compose ps -q core | head -n 1
}

write_marker() {
	local cid
	cid="$(core_cid)"
	docker exec "$cid" sh -c 'printf "t06 marker %s\n" "$(date -u +%s)" > /opt/data/t06-rehearsal-marker.txt'
}

marker_present() {
	local cid
	cid="$(core_cid)"
	docker exec "$cid" sh -c 'grep -q "t06 marker" /opt/data/t06-rehearsal-marker.txt'
}

env_mode() {
	local cid
	cid="$(core_cid)"
	docker exec "$cid" stat -c '%a %u:%g' /opt/data/.env
}

smoke() {
	local key=$1 out=$2
	(
		export CLANKA_CORE_API_KEY="$key"
		export CLANKA_CORE_API_PORT="$API_PORT"
		export CLANKA_CORE_WEBAPP_PORT="$WEB_PORT"
		export CLANKA_CORE_WEBAPP_USERNAME="$WEB_USER"
		export CLANKA_CORE_WEBAPP_PASSWORD="$WEB_PASS"
		export CLANKA_CORE_WEBAPP_SECRET="$WEB_SECRET"
		export SMOKE_ENV_FILE="$WORK/absent.env"
		export SMOKE_TIMEOUT=10
		bash "$ROOT/scripts/smoke.sh"
	) >"$out" 2>&1
}

expect_smoke_failure() {
	local desc=$1 key=$2 out=$3
	if smoke "$key" "$out"; then
		fail "$desc: smoke unexpectedly passed"
	fi
	if grep -qF -- "$API_KEY" "$out"; then
		fail "$desc: the API key leaked into smoke output"
	fi
}

volume_state() {
	local vol=$1
	docker run --rm --network none --user 0:0 -v "${PROJECT}_${vol}:/data:ro" \
		--entrypoint sh "$IMAGE" -c 'find /data -type f -exec sha256sum {} +' | sort
}

seed_volume() {
	local vol=$1 script=$2
	docker volume create "${PROJECT}_${vol}" >/dev/null
	docker run --rm --network none --user 0:0 -v "${PROJECT}_${vol}:/data" \
		--entrypoint sh "$IMAGE" -c "$script" >/dev/null
}

build_revision() {
	local rev=$1
	local dir="$WORK/build-$rev"
	mkdir -p "$dir"
	cat >"$dir/Dockerfile" <<EOF
FROM $IMAGE
LABEL com.clanka.t06.rehearsal.revision="$rev"
EOF
	docker build -q -t "clanka/core:$rev" "$dir" >/dev/null ||
		fail "could not build the $rev rehearsal image"
}

assert_image_revision() {
	local rev=$1 cid expected actual
	cid="$(core_cid)"
	expected="$(docker image inspect -f '{{.Id}}' "clanka/core:$rev")"
	actual="$(docker inspect -f '{{.Image}}' "$cid")"
	[[ "$expected" == "$actual" ]] ||
		fail "core is not running the $rev image (expected $expected, got $actual)"
	pass "core is running the $rev revision image"
}

# 1. Start the real core and prove the smoke check end-to-end.
start_core dev
write_marker
[[ "$(env_mode)" == "600 10000:10000" ]] ||
	fail "durable .env mode/owner is $(env_mode), want 600 10000:10000"
pass "core started with a 0600 hermes-owned durable .env"

smoke "$API_KEY" "$WORK/smoke-ok.log" || {
	cat "$WORK/smoke-ok.log" >&2
	fail "smoke failed against the running core"
}
grep -qF 'smoke: ok' "$WORK/smoke-ok.log" || fail "smoke did not report success"
if grep -qF -- "$API_KEY" "$WORK/smoke-ok.log"; then
	fail "the API key leaked into smoke output"
fi
pass "smoke passed end-to-end against the running core"

expect_smoke_failure "a bad API key" "wrong-$API_KEY" "$WORK/smoke-bad-key.log"
pass "smoke failed with a bad API key"

(
	unset CLANKA_CORE_API_KEY
	export CLANKA_CORE_API_PORT="$API_PORT"
	export CLANKA_CORE_WEBAPP_PORT="$WEB_PORT"
	export SMOKE_ENV_FILE="$WORK/absent.env"
	bash "$ROOT/scripts/smoke.sh"
) >"$WORK/smoke-missing-key.log" 2>&1 && fail "smoke passed with a missing API key"
pass "smoke failed with a missing API key"

compose stop core >/dev/null
expect_smoke_failure "a stopped core" "$API_KEY" "$WORK/smoke-stopped.log"
compose start core >/dev/null
wait_core || fail "core did not restart after the stopped-container check"
pass "smoke failed against a stopped core"

# 2. Backup, wipe and restore the disposable hermes-home.
BACKUP_OUT="$WORK/hermes-home.tar.gz"
CLANKA_TAG_CORE=dev bash "$ROOT/scripts/backup.sh" --project "$PROJECT" --out "$BACKUP_OUT" >"$WORK/backup.log" 2>&1 ||
	fail "backup failed: $(cat "$WORK/backup.log")"
[[ -f "$BACKUP_OUT" ]] || fail "backup archive was not created"
[[ "$(stat -c '%a' "$BACKUP_OUT")" == "600" ]] || fail "backup archive is not mode 0600"
BACKUP_LISTING="$(tar -tzf "$BACKUP_OUT")" || fail "backup archive does not list cleanly"
grep -qF './t06-rehearsal-marker.txt' <<<"$BACKUP_LISTING" ||
	fail "backup archive does not contain the marker"
pass "backup wrote a 0600 archive that lists the marker"

wait_core || fail "core did not return after the backup"
compose stop core >/dev/null
compose down --remove-orphans >/dev/null 2>&1 || true
docker volume rm "${PROJECT}_hermes-home" >/dev/null 2>&1 || fail "could not wipe the disposable hermes-home"
CLANKA_TAG_CORE=dev bash "$ROOT/scripts/backup.sh" --project "$PROJECT" --restore "$BACKUP_OUT" --volume hermes-home \
	>"$WORK/restore.log" 2>&1 || fail "restore failed: $(cat "$WORK/restore.log")"
pass "restore completed into a freshly created hermes-home"

start_core dev
marker_present || fail "the marker was not restored"
[[ "$(env_mode)" == "600 10000:10000" ]] ||
	fail "restored .env mode/owner is $(env_mode), want 600 10000:10000"
pass "restored hermes-home has the marker and a 0600 hermes-owned .env"

smoke "$API_KEY" "$WORK/smoke-restored.log" || {
	cat "$WORK/smoke-restored.log" >&2
	fail "smoke failed after the restore"
}
pass "smoke passed after the restore"

# 3. Legacy volumes are read-only inputs and survive the rollback untouched.
seed_volume assistant-data 'printf "legacy database\n" > /data/assistant.db && chmod 600 /data/assistant.db'
seed_volume assistant-voices 'printf "safetensors voice\n" > /data/t06-voice.safetensors && chmod 600 /data/t06-voice.safetensors'
seed_volume assistant-samples 'printf "wake samples\n" > /data/t06-sample.marker'
VOICE_BEFORE="$(volume_state assistant-voices)"
DATA_BEFORE="$(volume_state assistant-data)"
SAMPLES_BEFORE="$(volume_state assistant-samples)"

docker run --rm --network none --user 0:0 -v "${PROJECT}_assistant-voices:/voices:ro" \
	--entrypoint sh "$IMAGE" -c 'grep -q "safetensors voice" /voices/t06-voice.safetensors' ||
	fail "a read-only mount cannot see the synthetic voice state"
pass "a read-only mount sees the synthetic assistant-voices state"

# Keep a healthy reader running on assistant-voices:ro through a backup that
# does NOT use --no-stop. The RW-only writer probe must allow it (this is the
# Pocket TTS case), while a read-write writer would still be refused. Core is
# stopped first so hermes-home has no live writer of its own.
compose stop core >/dev/null
RO_READER="$(docker run -d --rm --network none --user 0:0 \
	-v "${PROJECT}_assistant-voices:/voices:ro" --entrypoint sh "$IMAGE" -c 'sleep 600')" ||
	fail "could not start a read-only voice reader"
[[ "$(docker inspect -f '{{.State.Running}}' "$RO_READER")" == "true" ]] ||
	fail "the read-only voice reader is not running"
CLANKA_TAG_CORE=dev bash "$ROOT/scripts/backup.sh" --project "$PROJECT" --include-legacy \
	--out "$WORK/hermes-home-with-legacy.tar.gz" >"$WORK/backup-legacy.log" 2>&1 ||
	fail "legacy backup failed while a healthy read-only voice reader was mounted: $(cat "$WORK/backup-legacy.log")"
[[ "$(docker inspect -f '{{.State.Running}}' "$RO_READER")" == "true" ]] ||
	fail "the read-only voice reader did not stay running through the backup"
docker rm -fv "$RO_READER" >/dev/null 2>&1 || true
RO_READER=""
pass "legacy backup succeeded without --no-stop beside a healthy read-only voice reader"
for vol in assistant-data assistant-voices assistant-samples; do
	archive="$(find "$WORK" -maxdepth 1 -name "${vol}-*.tar.gz" -print -quit)"
	[[ -n "$archive" ]] || fail "the $vol archive was not created"
	tar -tzf "$archive" >/dev/null || fail "the $vol archive does not list cleanly"
done
pass "legacy volumes were snapshotted read-only"

[[ "$(volume_state assistant-voices)" == "$VOICE_BEFORE" ]] ||
	fail "the assistant-voices volume changed during the backup"
[[ "$(volume_state assistant-data)" == "$DATA_BEFORE" ]] ||
	fail "the assistant-data volume changed during the backup"
[[ "$(volume_state assistant-samples)" == "$SAMPLES_BEFORE" ]] ||
	fail "the assistant-samples volume changed during the backup"
pass "legacy volumes are byte-identical after the backup"

# 4. Two local SHA-tagged revisions switch with --no-build, keeping the home.
build_revision "$REV_A"
build_revision "$REV_B"
[[ "$REV_A" != "$REV_B" ]] || fail "the two rehearsal revisions are not distinct"

switch_revision() {
	local rev=$1
	CLANKA_TAG_CORE="$rev" compose up -d --no-build --wait --wait-timeout 180 core >/dev/null ||
		fail "the $rev revision did not start"
	wait_core || fail "the $rev revision did not become healthy"
	assert_image_revision "$rev"
	marker_present || fail "hermes-home lost the marker on the $rev revision"
}

switch_revision "$REV_A"
switch_revision "$REV_B"
switch_revision "$REV_A"
pass "two-revision rollback switched A -> B -> A with --no-build"

[[ "$(volume_state assistant-voices)" == "$VOICE_BEFORE" ]] ||
	fail "the rollback changed the assistant-voices volume"
[[ "$(volume_state assistant-data)" == "$DATA_BEFORE" ]] ||
	fail "the rollback changed the assistant-data volume"
[[ "$(volume_state assistant-samples)" == "$SAMPLES_BEFORE" ]] ||
	fail "the rollback changed the assistant-samples volume"
pass "the rollback left every legacy volume untouched"

smoke "$API_KEY" "$WORK/smoke-rollback.log" || {
	cat "$WORK/smoke-rollback.log" >&2
	fail "smoke failed after the rollback"
}
pass "smoke passed after the rollback"

# 5. Corrupt restore leaves existing hermes-home files untouched.
compose stop core >/dev/null
printf 'corrupt-archive-bytes' >"$WORK/corrupt.tar.gz"
if CLANKA_TAG_CORE="$REV_A" bash "$ROOT/scripts/backup.sh" --project "$PROJECT" \
	--restore "$WORK/corrupt.tar.gz" --volume hermes-home >"$WORK/corrupt-restore.log" 2>&1; then
	fail "corrupt archive restore unexpectedly succeeded"
fi
start_core "$REV_A"
marker_present || fail "corrupt restore damaged the existing marker in hermes-home"
pass "corrupt restore failed before modifying existing hermes-home data"

# 6. Voice container serves container-loopback /busy with zero host port
# publications on internal-only networks (the exact deploy-watch docker exec path).
cat >"$WORK/voice-busy-override.yml" <<EOF
services:
  voice:
    profiles: !reset []
    image: $VOICE_IMAGE
    depends_on: !reset []
    volumes: !override
      - voice-state:/data
    environment:
      VOICE_MIC: "false"
      VOICE_SINK: "null"
      VOICE_DUCK: "false"
      VOICE_MCP_TOKEN: "t06-voice-mcp-token-at-least-16-bytes"
      VOICE_HERMES_API_KEY: "$API_KEY"
EOF
docker compose --project-name "$PROJECT" --project-directory "$ROOT" \
	--env-file "$WORK/compose.env" -f "$ROOT/docker-compose.yml" -f "$WORK/voice-busy-override.yml" \
	up -d --no-build --no-deps voice >/dev/null || fail "disposable voice container failed to start"
VOICE_CID="$(compose --profile voice ps -q voice | head -n 1)"
[[ -n "$VOICE_CID" ]] || fail "voice container ID missing"
python3 - "$VOICE_CID" <<'PY' || fail "voice container bindings or /data mount violate policy"
import json, subprocess, sys
data = json.loads(subprocess.check_output(["docker", "inspect", sys.argv[1]], text=True))[0]
bindings = data["HostConfig"].get("PortBindings") or {}
assert bindings == {}, f"expected zero host PortBindings on voice, got {bindings}"
mounts = {m["Destination"] for m in data.get("Mounts") or []}
assert "/data" in mounts, f"expected voice-state:/data mount on voice, got {mounts}"
PY
busy_json=""
for _ in $(seq 1 30); do
	if busy_json="$(docker exec "$VOICE_CID" wget -q -T 3 -O - http://127.0.0.1:8789/busy 2>/dev/null)"; then
		break
	fi
	sleep 1
done
[[ -n "$busy_json" ]] || fail "voice container-loopback /busy did not answer via docker exec"
python3 - "$busy_json" <<'PY' || fail "voice /busy payload did not match deploy-watch schema: $busy_json"
import json, sys
payload = json.loads(sys.argv[1])
assert payload == {"busy": False, "reasons": []}, payload
PY
pass "voice container serves container-loopback /busy via docker exec with zero host ports on internal networks"

# 7. Real cross-generation rollback abort rehearsal: run the real deploy.sh
# (bare, without COMPOSE_FILE set) from a staged voice generation started with
# the documented two-file overlay (docker-compose.yml + docker-compose.voice.yml)
# toward a legacy generation (no overlay, silent-skip smoke), under
# COMPOSE_REMOVE_ORPHANS=1, with a neighboring foreign Compose project running
# its own wakeword AND with the mutable local wakeword tag moved to a DIFFERENT
# image after startup. Prove abort:
#   - refuses the silent smoke skip,
#   - survives COMPOSE_REMOVE_ORPHANS=1 and stops the newly started assistant,
#   - restores wakeword onto voice-models using the original immutable .Image ID
#     (NOT the moved mutable tag!),
#   - recovers the preserved voice container connected to wakeword and /busy,
#   - leaves the neighboring foreign project's container untouched and running.
compose --profile '*' down --remove-orphans >/dev/null 2>&1 || true
XGEN_PROJECT="${PROJECT}-xgen"
XGEN_FOREIGN_PROJECT="${PROJECT}-xgen-foreign"
XGEN_REPO="$WORK/xgen-repo"
XGEN_FOREIGN_DIR="$WORK/xgen-foreign"
XGEN_DEV_TAG="t06-xgen-${RANDOM}"
mkdir -p "$XGEN_REPO/scripts" "$XGEN_FOREIGN_DIR"
git -C "$XGEN_REPO" init -q -b main
git -C "$XGEN_REPO" config user.email "t06-rehearsal@example.invalid"
git -C "$XGEN_REPO" config user.name "T-06 Rehearsal"
cp "$ROOT/scripts/deploy.sh" "$XGEN_REPO/scripts/deploy.sh"
cp "$ROOT/scripts/prune-images.sh" "$XGEN_REPO/scripts/prune-images.sh"
chmod +x "$XGEN_REPO/scripts/deploy.sh" "$XGEN_REPO/scripts/prune-images.sh"

# Commit 1: true legacy generation (single docker-compose.yml, NO voice overlay,
# wakeword on default only, assistant on default, baseline silent-skip smoke).
cat >"$XGEN_REPO/docker-compose.yml" <<'YAML'
services:
  assistant:
    image: clanka/assistant:${GIT_SHA:-dev}
    entrypoint: ["sh", "-c", "sleep 600"]
    healthcheck:
      test: ["CMD", "true"]
      interval: 1s
      timeout: 2s
      retries: 3
  wakeword:
    image: clanka/wakeword:${GIT_SHA:-dev}
    entrypoint: ["sh", "-c", "sleep 600"]
    healthcheck:
      test: ["CMD", "true"]
      interval: 1s
      timeout: 2s
      retries: 3
YAML
cat >"$XGEN_REPO/scripts/smoke.sh" <<'EOF'
#!/usr/bin/env bash
printf 'smoke: warning: ASSISTANT_DASHBOARD_OWNER is empty (Dashboard is off); skipping smoke turn\n' >&2
exit 0
EOF
chmod +x "$XGEN_REPO/scripts/smoke.sh"
git -C "$XGEN_REPO" add -A
git -C "$XGEN_REPO" commit -qm "legacy generation"
XGEN_LEGACY_SHA="$(git -C "$XGEN_REPO" rev-parse --short HEAD)"
docker tag "$VOICE_IMAGE" "clanka/assistant:$XGEN_LEGACY_SHA"
docker tag "$VOICE_IMAGE" "clanka/wakeword:$XGEN_LEGACY_SHA"
docker tag "$VOICE_IMAGE" "clanka/wakeword:$XGEN_DEV_TAG"
docker tag "$VOICE_IMAGE" "clanka/voice:$XGEN_DEV_TAG"
XGEN_ORIG_WAKE_IMG_ID="$(docker image inspect -f '{{.Id}}' "$VOICE_IMAGE")"
XGEN_MOVED_IMG_ID="$(docker image inspect -f '{{.Id}}' "$IMAGE")"
[[ "$XGEN_ORIG_WAKE_IMG_ID" != "$XGEN_MOVED_IMG_ID" ]] ||
	fail "expected distinct image IDs for voice and core to prove mutable-tag pinning"

# Commit 2: staged Hermes generation with the documented two-file overlay
# (base docker-compose.yml keeps assistant default and voice profiled;
# docker-compose.voice.yml moves assistant to legacy and activates voice).
cat >"$XGEN_REPO/docker-compose.yml" <<YAML
networks:
  voice-models:
    internal: true
services:
  assistant:
    image: clanka/assistant:\${CLANKA_TAG_ASSISTANT:-\${GIT_SHA:-dev}}
    entrypoint: ["sh", "-c", "sleep 600"]
  wakeword:
    image: clanka/wakeword:\${CLANKA_TAG_WAKEWORD:-\${GIT_SHA:-dev}}
    entrypoint: ["sh", "-c", "sleep 600"]
    networks:
      - default
      - voice-models
    healthcheck:
      test: ["CMD", "true"]
      interval: 1s
      timeout: 2s
      retries: 3
  voice:
    profiles: ["voice"]
    image: clanka/voice:\${CLANKA_TAG_VOICE:-\${GIT_SHA:-dev}}
    networks:
      - voice-models
    environment:
      VOICE_MIC: "false"
      VOICE_SINK: "null"
      VOICE_DUCK: "false"
      VOICE_BUSY_ADDR: "127.0.0.1:8789"
      VOICE_MCP_TOKEN: "t06-voice-mcp-token-at-least-16-bytes"
      VOICE_HERMES_API_KEY: "$API_KEY"
YAML
cat >"$XGEN_REPO/docker-compose.voice.yml" <<'YAML'
services:
  assistant:
    profiles: ["legacy"]
  voice:
    profiles: !reset []
YAML
cat >"$XGEN_REPO/scripts/smoke.sh" <<'EOF'
#!/usr/bin/env bash
echo "smoke: ok"
EOF
chmod +x "$XGEN_REPO/scripts/smoke.sh"
git -C "$XGEN_REPO" add -A
git -C "$XGEN_REPO" commit -qm "staged generation with voice overlay"
XGEN_STAGED_SHA="$(git -C "$XGEN_REPO" rev-parse HEAD)"

# Start a neighboring foreign Compose project with both a wakeword container
# (using a different image) and a voice container to prove default host-wide
# rollback refuses without stopping any foreign or local container.
cat >"$XGEN_FOREIGN_DIR/docker-compose.yml" <<YAML
services:
  wakeword:
    image: $IMAGE
    entrypoint: ["sh", "-c", "sleep 600"]
  voice:
    image: $VOICE_IMAGE
    entrypoint: ["sh", "-c", "sleep 600"]
YAML
COMPOSE_PROJECT_NAME="$XGEN_FOREIGN_PROJECT" docker compose -f "$XGEN_FOREIGN_DIR/docker-compose.yml" \
	up -d --no-build wakeword voice >/dev/null ||
	fail "could not start neighboring foreign project containers"
XGEN_FOREIGN_CID="$(COMPOSE_PROJECT_NAME="$XGEN_FOREIGN_PROJECT" docker compose -f "$XGEN_FOREIGN_DIR/docker-compose.yml" ps -q wakeword | head -n 1)"
XGEN_FOREIGN_VOICE_CID="$(COMPOSE_PROJECT_NAME="$XGEN_FOREIGN_PROJECT" docker compose -f "$XGEN_FOREIGN_DIR/docker-compose.yml" ps -q voice | head -n 1)"
[[ -n "$XGEN_FOREIGN_CID" && -n "$XGEN_FOREIGN_VOICE_CID" ]] || fail "neighboring foreign container IDs missing"

# Start Commit 2 via the documented two-file staging overlay.
COMPOSE_PROJECT_NAME="$XGEN_PROJECT" CLANKA_TAG_WAKEWORD="$XGEN_DEV_TAG" CLANKA_TAG_VOICE="$XGEN_DEV_TAG" \
	docker compose -f "$XGEN_REPO/docker-compose.yml" -f "$XGEN_REPO/docker-compose.voice.yml" \
	up -d --no-build wakeword voice >/dev/null ||
	fail "could not start disposable staged cross-generation stack"
XGEN_VOICE_BEFORE="$(COMPOSE_PROJECT_NAME="$XGEN_PROJECT" docker compose -f "$XGEN_REPO/docker-compose.yml" -f "$XGEN_REPO/docker-compose.voice.yml" ps -q voice | head -n 1)"
[[ -n "$XGEN_VOICE_BEFORE" ]] || fail "cross-generation staged voice container missing"

# 7a. Default host-wide rollback must refuse when a foreign project owns voice,
# leaving both the foreign voice container and our own voice container running
# with unchanged StartedAt timestamps (no transient stop/restart).
XGEN_FOREIGN_STARTED="$(docker inspect -f '{{.State.StartedAt}}' "$XGEN_FOREIGN_VOICE_CID")"
XGEN_LOCAL_STARTED="$(docker inspect -f '{{.State.StartedAt}}' "$XGEN_VOICE_BEFORE")"
if (
	cd "$XGEN_REPO"
	unset COMPOSE_FILE COMPOSE_PROFILES DEPLOY_AUDIO_OWNER_SCOPE
	COMPOSE_PROJECT_NAME="$XGEN_PROJECT" \
		DEPLOY_HEALTH_TIMEOUT=30 \
		DEPLOY_POLL_INTERVAL=0.5 \
		bash scripts/deploy.sh "$XGEN_LEGACY_SHA"
) >"$WORK/xgen-foreign-refuse.log" 2>&1; then
	cat "$WORK/xgen-foreign-refuse.log" >&2
	fail "rollback unexpectedly succeeded while a foreign project owned voice"
fi
grep -qF "another Compose project" "$WORK/xgen-foreign-refuse.log" || {
	cat "$WORK/xgen-foreign-refuse.log" >&2
	fail "rollback did not explain the foreign audio owner refusal"
}
[[ "$(docker inspect -f '{{.State.Running}}' "$XGEN_FOREIGN_VOICE_CID")" == "true" ]] ||
	fail "rollback stopped a foreign project's voice container"
[[ "$(docker inspect -f '{{.State.StartedAt}}' "$XGEN_FOREIGN_VOICE_CID")" == "$XGEN_FOREIGN_STARTED" ]] ||
	fail "foreign voice container restarted transiently during refusal"
[[ "$(docker inspect -f '{{.State.Running}}' "$XGEN_VOICE_BEFORE")" == "true" ]] ||
	fail "rollback stopped local voice before refusing on foreign audio owner"
[[ "$(docker inspect -f '{{.State.StartedAt}}' "$XGEN_VOICE_BEFORE")" == "$XGEN_LOCAL_STARTED" ]] ||
	fail "local voice container restarted transiently during refusal"
[[ "$(git -C "$XGEN_REPO" rev-parse HEAD)" == "$XGEN_STAGED_SHA" ]] ||
	fail "foreign-owner refusal did not restore Git HEAD"
docker rm -fv "$XGEN_FOREIGN_VOICE_CID" >/dev/null 2>&1 || true

# Move the mutable wakeword tag to a DIFFERENT image after startup to prove
# abort recovery pins the running container's immutable .Image ID, not the tag.
docker tag "$IMAGE" "clanka/wakeword:$XGEN_DEV_TAG"

# 7b. Invoke bare deploy.sh WITHOUT COMPOSE_FILE so deploy.sh must auto-detect
# the active two-file staging overlay, drop it for legacy Commit 1, and replay
# it with the pinned immutable image IDs on abort. On a clean host this uses
# the default host-wide audio-owner scope; if an unrelated pre-existing dev
# container holds voice on this shared host, scope the rehearsal check to the
# disposable project so we never disturb the unrelated container.
XGEN_SCOPE="host"
if [[ -n "$(docker ps --filter "label=com.docker.compose.service=voice" --format '{{.Label "com.docker.compose.project"}}' | grep -vxF "$XGEN_PROJECT" || true)" ]]; then
	XGEN_SCOPE="project"
fi
if (
	cd "$XGEN_REPO"
	unset COMPOSE_FILE COMPOSE_PROFILES
	COMPOSE_PROJECT_NAME="$XGEN_PROJECT" \
		COMPOSE_REMOVE_ORPHANS=1 \
		DEPLOY_AUDIO_OWNER_SCOPE="$XGEN_SCOPE" \
		DEPLOY_HEALTH_TIMEOUT=30 \
		DEPLOY_POLL_INTERVAL=0.5 \
		bash scripts/deploy.sh "$XGEN_LEGACY_SHA"
) >"$WORK/xgen-rollback.log" 2>&1; then
	cat "$WORK/xgen-rollback.log" >&2
	fail "cross-generation rollback unexpectedly succeeded despite silent smoke skip"
fi
grep -qF "skipped without probing" "$WORK/xgen-rollback.log" || {
	cat "$WORK/xgen-rollback.log" >&2
	fail "cross-generation rollback did not fail closed on silent smoke skip"
}
[[ "$(git -C "$XGEN_REPO" rev-parse HEAD)" == "$XGEN_STAGED_SHA" ]] ||
	fail "aborted cross-generation rollback did not restore Git HEAD"
[[ ! -e "$XGEN_REPO/.git/deployed-sha" ]] ||
	fail "aborted cross-generation rollback wrote deployed-sha"
XGEN_ASSISTANT_AFTER="$(docker ps -q --filter "label=com.docker.compose.project=$XGEN_PROJECT" --filter "label=com.docker.compose.service=assistant")"
[[ -z "$XGEN_ASSISTANT_AFTER" ]] ||
	fail "newly started legacy assistant was left running after aborted rollback"
XGEN_VOICE_AFTER="$(COMPOSE_PROJECT_NAME="$XGEN_PROJECT" docker compose -f "$XGEN_REPO/docker-compose.yml" -f "$XGEN_REPO/docker-compose.voice.yml" ps -q voice | head -n 1)"
[[ "$XGEN_VOICE_AFTER" == "$XGEN_VOICE_BEFORE" ]] ||
	fail "preserved voice container did not survive COMPOSE_REMOVE_ORPHANS=1 and restart (before=$XGEN_VOICE_BEFORE after=$XGEN_VOICE_AFTER)"
[[ "$(docker inspect -f '{{.State.Running}}' "$XGEN_VOICE_AFTER")" == "true" ]] ||
	fail "recovered voice container is not running"
XGEN_WAKE_AFTER="$(COMPOSE_PROJECT_NAME="$XGEN_PROJECT" docker compose -f "$XGEN_REPO/docker-compose.yml" -f "$XGEN_REPO/docker-compose.voice.yml" ps -q wakeword | head -n 1)"
[[ -n "$XGEN_WAKE_AFTER" ]] || fail "recovered wakeword container missing"
[[ "$(docker inspect -f '{{.Image}}' "$XGEN_WAKE_AFTER")" == "$XGEN_ORIG_WAKE_IMG_ID" ]] ||
	fail "recovered wakeword did not restore immutable .Image ID (got $(docker inspect -f '{{.Image}}' "$XGEN_WAKE_AFTER"), want $XGEN_ORIG_WAKE_IMG_ID)"
python3 - "$XGEN_WAKE_AFTER" "${XGEN_PROJECT}_voice-models" <<'PY' || fail "recovered wakeword is not reattached to voice-models"
import json, subprocess, sys
data = json.loads(subprocess.check_output(["docker", "inspect", sys.argv[1]], text=True))[0]
nets = (data.get("NetworkSettings") or {}).get("Networks") or {}
assert sys.argv[2] in nets, f"expected {sys.argv[2]} in {list(nets)}"
PY
docker exec "$XGEN_VOICE_AFTER" getent hosts wakeword >/dev/null 2>&1 ||
	fail "recovered voice container cannot resolve wakeword over voice-models"
xgen_busy=""
for _ in $(seq 1 30); do
	if xgen_busy="$(docker exec "$XGEN_VOICE_AFTER" wget -q -T 3 -O - http://127.0.0.1:8789/busy 2>/dev/null)"; then
		break
	fi
	sleep 1
done
[[ -n "$xgen_busy" ]] || fail "recovered voice /busy did not answer after aborted rollback"
[[ "$(docker inspect -f '{{.State.Running}}' "$XGEN_FOREIGN_CID")" == "true" ]] ||
	fail "neighboring foreign project container was disturbed by rollback"
docker compose --project-name "$XGEN_PROJECT" -f "$XGEN_REPO/docker-compose.yml" -f "$XGEN_REPO/docker-compose.voice.yml" --profile '*' down --remove-orphans -v >/dev/null 2>&1 || true
docker compose --project-name "$XGEN_FOREIGN_PROJECT" -f "$XGEN_FOREIGN_DIR/docker-compose.yml" --profile '*' down --remove-orphans -v >/dev/null 2>&1 || true
pass "real cross-generation rollback abort auto-detected voice overlay, refused silent smoke skip, survived COMPOSE_REMOVE_ORPHANS=1, stopped assistant, restored wakeword with immutable .Image ID despite moved tag, recovered voice, and left neighboring project untouched"

pass "all disposable T-06 rehearsal checks passed in project $PROJECT"
