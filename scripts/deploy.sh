#!/usr/bin/env bash
# Deploy the Compose stack on this host (the Pi, or a dev-box clone).
#
#   scripts/deploy.sh            pull the current branch, fetch the arm64
#                                images CI published for it (building any that
#                                are missing), tag them by content key (and
#                                the SHA, for rollback), start the stack and
#                                wait for health. Only services whose image or
#                                config changed are recreated.
#   scripts/deploy.sh <commit>   check that commit out and reuse the images
#                                already built for it (no rebuild); the SHA
#                                tags are used directly, no content-key tags
#
# Health checks are bounded by DEPLOY_HEALTH_TIMEOUT seconds (default 180).
# A slow assistant cold start (model rescan, first boot, a loaded Pi) can take
# longer than Docker's own start_period + retries, so a transient `unhealthy`
# that began within DEPLOY_COLD_START_GRACE seconds of the container's start is
# tolerated and re-checked rather than treated as a failed deploy (default 150).
# Every service the active Compose profiles expect is checked, and a container
# that exits or dies right after `up` fails the deploy instead of being skipped.
# On failure the script prints `docker compose ps` and the logs of the
# unhealthy services, then exits non-zero.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
if [[ -f "$SCRIPT_DIR/lib/dotenv.sh" ]]; then
	# shellcheck source=lib/dotenv.sh
	source "$SCRIPT_DIR/lib/dotenv.sh"
fi
HEALTH_TIMEOUT="${DEPLOY_HEALTH_TIMEOUT:-180}"
POLL_INTERVAL="${DEPLOY_POLL_INTERVAL:-2}"
# A crash-loop (`exited`/`dead`) is a real failure and is never within grace.
COLD_START_GRACE="${DEPLOY_COLD_START_GRACE:-150}"
AUDIO_OWNER_SCOPE="${DEPLOY_AUDIO_OWNER_SCOPE:-host}"
# Where .github/workflows/images.yml publishes <service>:key-<key>. Empty
# builds every image on this host, as before CI published them.
REGISTRY="${DEPLOY_REGISTRY-ghcr.io/jairik/clanka-bot}"

log() { printf 'deploy: %s\n' "$*"; }
warn() { printf 'deploy: warning: %s\n' "$*" >&2; }
die() {
	printf 'deploy: error: %s\n' "$*" >&2
	exit 1
}

usage() {
	cat <<'EOF'
Usage: scripts/deploy.sh [SHA]
       scripts/deploy.sh --check-audio-owner

Without a SHA: pull the current branch with --ff-only, pull the images CI
published for this checkout (matched by content key, scripts/image-keys.py),
run each as clanka/<service>:key-<key> (also tagged with the short SHA for
rollback), reuse any already on this host, build only the ones that are not
published, start the stack, wait for every health check and prune old image
sets (best effort; see scripts/prune-images.sh). Compose recreates only the
services whose image or config changed; the rest keep running.
A branch with commits that are not on its upstream is refused: only pushed
commits are deployed.

With a SHA: check that commit out, resolve the receiver profile, verify every
image it will run (including the spotify image) already exists locally and
start the stack with --no-build. This is the rollback path; it never computes
or restores content-key tags. If the rollback aborts before `docker compose up`
succeeds, the original checkout is restored and any staged voice/lights
containers it stopped are started again, unless the legacy assistant is
running (two audio owners must not fight for Pulse/BlueZ). Running staged
voice/lights containers are stopped before a rollback to the legacy assistant
generation, and the prune runs after the health wait.

--check-audio-owner: run only the single-audio-owner/BlueZ preflight (used by
Makefile `up`/`spotify-up`) and exit 0 when the running stack has exactly one
audio owner.

Environment:
  DEPLOY_HEALTH_TIMEOUT  seconds to wait for health checks (default 180)
  DEPLOY_POLL_INTERVAL   seconds between health checks (default 2)
  DEPLOY_COLD_START_GRACE  seconds after a container's start during which a
                          transient 'unhealthy' is retried, not failed
                          (default 150; must exceed the assistant start_period
                          plus its retries x interval)
  DEPLOY_KEEP_IMAGES     newest image sets to keep (default 3)
  DEPLOY_PINNED_SHAS     comma-separated SHA prefixes the prune must keep
  DEPLOY_PRUNE_BUILD_CACHE  1 also prunes the build cache (off by default)
  DEPLOY_REGISTRY        where CI publishes images
                          (default ghcr.io/jairik/clanka-bot); empty builds
                          every image on this host
  DEPLOY_SMOKE           run smoke turn after health wait (default 1)
EOF
}

# A rollback checks out a detached commit before it can read that commit's
# Compose file. While ROLLBACK_PENDING is 1 (through `up`, health and smoke),
# the stopped staged audio containers stay preserved (`--remove-orphans=false`,
# overriding any COMPOSE_REMOVE_ORPHANS=1). Before checkout, rollback resolves
# the active Compose project and source file set (including the voice staging
# overlay when active), captures the original services, Compose profiles,
# running audio owners, and each running container's immutable `.Image` ID. On
# abort, the original Git ref, Compose files and profiles are restored, any
# newly started legacy assistant in this project is stopped first so two owners
# never fight over Pulse/BlueZ, shared dependency services are restored with
# `--pull never` using an ephemeral override pinning the immutable image IDs
# and verified ready, and the original audio owners are restarted or reconciled.
# Only after health and a real (non-skipped) smoke pass are orphans pruned and
# ROLLBACK_PENDING cleared.
ROLLBACK_PROJECT=""
ROLLBACK_ORIGINAL_REF=""
ROLLBACK_ORIGINAL_SHA=""
ROLLBACK_RECOVERY_BASE_FILES=()
ROLLBACK_ORIGINAL_PROFILES_SET=0
ROLLBACK_ORIGINAL_PROFILES=""
ROLLBACK_CALLER_PROFILES_SET=0
ROLLBACK_CALLER_PROFILES=""
ROLLBACK_EFFECTIVE_PROFILES=""
ROLLBACK_AUTO_LIGHTS_PROFILE=0
ROLLBACK_ORIGINAL_GIT_SHA_SET=0
ROLLBACK_ORIGINAL_GIT_SHA=""
ROLLBACK_PENDING=0
ROLLBACK_UP_ATTEMPTED=0
ROLLBACK_ASSISTANT_PREEXISTING=0
ROLLBACK_ORIGINAL_ASSISTANT_RUNNING=0
ROLLBACK_RECOVERY_OVERRIDE=""
ROLLBACK_ORIGINAL_DEPS=()
ROLLBACK_ORIGINAL_STOPPED_DEPS=()
ROLLBACK_ORIGINAL_RUNNING_OWNERS=()
ROLLBACK_STOPPED_CONTAINERS=()
declare -A ROLLBACK_ORIGINAL_TAG=()
declare -A ROLLBACK_ORIGINAL_IMAGE_ID=()

# Strict OCI/Docker immutable image ID check (full 64-hex SHA-256 digest).
is_immutable_image_id() {
	[[ "${1:-}" =~ ^sha256:[0-9a-f]{64}$ ]]
}

# Comma-separated Compose profile list helpers that split across newlines,
# trim leading/trailing whitespace (matching Compose), and preserve unrelated
# profiles.
profiles_has() {
	local list=$1 needle=$2 item
	local -a items=()
	needle="${needle#"${needle%%[![:space:]]*}"}"
	needle="${needle%"${needle##*[![:space:]]}"}"
	IFS=',' read -r -d '' -a items < <(printf '%s\0' "$list") || true
	for item in "${items[@]}"; do
		item="${item#"${item%%[![:space:]]*}"}"
		item="${item%"${item##*[![:space:]]}"}"
		[[ "$item" == "$needle" ]] && return 0
	done
	return 1
}

profiles_add() {
	local list=$1 add=$2 item out=""
	local -a items=()
	add="${add#"${add%%[![:space:]]*}"}"
	add="${add%"${add##*[![:space:]]}"}"
	IFS=',' read -r -d '' -a items < <(printf '%s\0' "$list") || true
	for item in "${items[@]}"; do
		item="${item#"${item%%[![:space:]]*}"}"
		item="${item%"${item##*[![:space:]]}"}"
		[[ -n "$item" ]] || continue
		if ! profiles_has "$out" "$item"; then
			out="${out:+${out},}${item}"
		fi
	done
	if [[ -n "$add" ]] && ! profiles_has "$out" "$add"; then
		out="${out:+${out},}${add}"
	fi
	printf '%s\n' "$out"
}

profiles_remove() {
	local list=$1 drop=$2 item out=""
	local -a items=()
	drop="${drop#"${drop%%[![:space:]]*}"}"
	drop="${drop%"${drop##*[![:space:]]}"}"
	IFS=',' read -r -d '' -a items < <(printf '%s\0' "$list") || true
	for item in "${items[@]}"; do
		item="${item#"${item%%[![:space:]]*}"}"
		item="${item%"${item##*[![:space:]]}"}"
		[[ -n "$item" && "$item" != "$drop" ]] || continue
		if ! profiles_has "$out" "$item"; then
			out="${out:+${out},}${item}"
		fi
	done
	printf '%s\n' "$out"
}

# Check whether a string is a valid Bash identifier (Compose allows dotted
# service names like `tool.adapter`, which cannot be exported as CLANKA_TAG_*).
is_valid_shell_var() {
	[[ "${1:-}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]
}

# Compose splits on the whole separator, even when a path contains part of it.
split_compose_files() {
	local list=$1 separator=$2 path
	local -n result=$3
	result=()
	while [[ "$list" == *"$separator"* ]]; do
		path="${list%%"$separator"*}"
		[[ -z "$path" ]] || result+=("$path")
		list="${list#*"$separator"}"
	done
	[[ -z "$list" ]] || result+=("$list")
}

# Keep Compose's normal dotenv and project-directory lookup. Choose a
# separator absent from every path so a generated override stays one file.
export_compose_files() {
	local separator=: path joined=""
	for path in "$@"; do
		if [[ "$separator" == : && "$path" == *:* ]]; then
			separator='|:'
		fi
		while [[ "$path" == *"$separator"* ]]; do
			separator+=:
		done
	done
	for path in "$@"; do
		joined="${joined:+$joined$separator}$path"
	done
	export COMPOSE_FILE="$joined" COMPOSE_PATH_SEPARATOR="$separator"
}

# Match Compose's implicit base and override precedence.
resolve_default_rollback_files() {
	local cand
	ROLLBACK_RECOVERY_BASE_FILES=()
	for cand in compose.yaml compose.yml docker-compose.yml docker-compose.yaml; do
		if [[ -f "$ROOT/$cand" ]]; then
			ROLLBACK_RECOVERY_BASE_FILES=("$ROOT/$cand")
			break
		fi
	done
	((${#ROLLBACK_RECOVERY_BASE_FILES[@]} > 0)) || return 1
	for cand in compose.override.yml compose.override.yaml docker-compose.override.yml docker-compose.override.yaml; do
		if [[ -f "$ROOT/$cand" ]]; then
			ROLLBACK_RECOVERY_BASE_FILES+=("$ROOT/$cand")
			break
		fi
	done
}

json_probe_env_key() {
	local key=$1
	python3 -I -c '
import json, sys
key = sys.argv[1]
try:
    cfg = json.load(sys.stdin)
    svc = (cfg.get("services") or {}).get("_clanka_env_probe") or {}
    env = svc.get("environment") or {}
    val = env.get(key)
    if isinstance(val, str):
        sys.stdout.write(val)
    else:
        sys.exit(2)
except Exception:
    sys.exit(1)
' "$key"
}

# With no files this reads the root environment. Explicit -f can select the
# first file's .env instead, so consult it only when the root value is absent.
probe_compose_env() {
	local json
	if ! json="$(docker compose "$@" -f - config --format json 2>/dev/null <<'YAML'
services:
  _clanka_env_probe:
    image: scratch
    environment:
      COMPOSE_FILE: "${COMPOSE_FILE:-}"
      COMPOSE_PATH_SEPARATOR: "${COMPOSE_PATH_SEPARATOR:-}"
      COMPOSE_PROFILES: "${COMPOSE_PROFILES:-}"
      COMPOSE_PROFILES_SET: "${COMPOSE_PROFILES+1}"
YAML
	)"; then
		die "cannot resolve Compose environment"
	fi
	printf '%s\n' "$json"
}

# Read only the interpolated profile value so multiline dotenv values cannot
# be confused with separate variables.
resolve_compose_env_profiles() {
	local json root_profiles_set eff_file eff_sep item
	local -a file_list=() f_args=()
	json="$(probe_compose_env)" || return 1
	root_profiles_set="$(json_probe_env_key COMPOSE_PROFILES_SET <<<"$json")" ||
		die "cannot parse Compose environment JSON for profile presence"
	if [[ "$root_profiles_set" == "1" ]]; then
		json_probe_env_key COMPOSE_PROFILES <<<"$json" ||
			die "cannot parse Compose environment JSON for COMPOSE_PROFILES"
		return
	fi
	eff_file="$(json_probe_env_key COMPOSE_FILE <<<"$json")" ||
		die "cannot parse Compose environment JSON for COMPOSE_FILE"
	eff_sep="$(json_probe_env_key COMPOSE_PATH_SEPARATOR <<<"$json")" ||
		die "cannot parse Compose environment JSON for COMPOSE_PATH_SEPARATOR"
	split_compose_files "$eff_file" "${eff_sep:-:}" file_list
	for item in "${file_list[@]}"; do
		f_args+=(-f "$item")
	done
	if ((${#f_args[@]} > 0)); then
		json="$(probe_compose_env "${f_args[@]}")" || return 1
	fi
	json_probe_env_key COMPOSE_PROFILES <<<"$json" ||
		die "cannot parse Compose environment JSON for COMPOSE_PROFILES"
}

array_contains() {
	local needle=$1 item
	shift
	for item in "$@"; do
		[[ "$item" == "$needle" ]] && return 0
	done
	return 1
}

# Capture and validate a running container's immutable 64-hex SHA-256 `.Image`
# ID before checkout so abort recovery can pin the exact original image contents
# and never substitute a moved mutable tag.
capture_rollback_service_image() {
	local svc=$1 cid=$2 img_id img
	img_id="$(docker inspect -f '{{.Image}}' "$cid" 2>/dev/null)" ||
		die "cannot inspect running image ID for $svc before rollback"
	is_immutable_image_id "$img_id" ||
		die "unusable running image ID '${img_id:-empty}' for $svc before rollback"
	docker image inspect "$img_id" >/dev/null 2>&1 ||
		die "running image ID $img_id for $svc is not available locally for rollback recovery"
	ROLLBACK_ORIGINAL_IMAGE_ID[$svc]="$img_id"
	img="$(docker inspect -f '{{.Config.Image}}' "$cid" 2>/dev/null || true)"
	if [[ "$img" == *:* && "$img" != *" "* ]]; then
		ROLLBACK_ORIGINAL_TAG[$svc]="${img##*:}"
	fi
}

# Resolve the Compose project name that owns this checkout so inventory, stops,
# and abort recovery touch only this project's containers (never a neighboring
# Compose project on the same Docker host).
resolve_rollback_project() {
	if [[ -n "${COMPOSE_PROJECT_NAME:-}" ]]; then
		ROLLBACK_PROJECT="$COMPOSE_PROJECT_NAME"
		return 0
	fi
	local json name=""
	if json="$(docker compose config --format json 2>/dev/null)"; then
		name="$(python3 -I -c 'import json, sys
try:
    print(json.load(sys.stdin).get("name") or "")
except Exception:
    pass' <<<"$json" 2>/dev/null || true)"
	fi
	if [[ -n "$name" ]]; then
		ROLLBACK_PROJECT="$name"
	else
		ROLLBACK_PROJECT="$(basename "$ROOT" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9_-]//g')"
	fi
	[[ -n "$ROLLBACK_PROJECT" ]] || die "cannot determine Compose project name before rollback"
}

# Running container IDs for $svc scoped strictly to $ROLLBACK_PROJECT.
project_service_cids() {
	local svc=$1
	docker ps -q \
		--filter "label=com.docker.compose.project=$ROLLBACK_PROJECT" \
		--filter "label=com.docker.compose.service=$svc" 2>/dev/null
}

# Fail closed when the probe fails: assume the assistant is (or may be) running
# and leave the stopped owners stopped rather than start a competing audio
# owner.
assistant_container_present() {
	local out
	if [[ -n "$ROLLBACK_PROJECT" ]]; then
		if ! out="$(project_service_cids assistant)"; then
			return 0
		fi
	elif ! out="$(docker ps -q --filter label=com.docker.compose.service=assistant 2>/dev/null)"; then
		return 0
	fi
	[[ -n "$out" ]]
}

# Wait for recovered staged dependency or audio-owner services to report
# healthy/running without calling exit/die (safe inside the EXIT trap).
wait_for_recovered_services() {
	local deadline=$((SECONDS + HEALTH_TIMEOUT)) svc cids cid raw status started_at age
	local -a failing pending
	while :; do
		failing=()
		pending=()
		for svc in "$@"; do
			if ! cids="$(docker compose --profile '*' ps -a -q "$svc" 2>/dev/null)"; then
				warn "could not inspect recovered service $svc"
				return 1
			fi
			cid="$(head -n 1 <<<"$cids")"
			if [[ -z "$cid" ]]; then
				pending+=("$svc (no container)")
				continue
			fi
			raw="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}} {{.State.StartedAt}}{{else}}{{.State.Status}} {{.State.StartedAt}}{{end}}' "$cid" 2>/dev/null || echo missing)"
			status="${raw%% *}"
			started_at="${raw#* }"
			if [[ "$status" == "$started_at" ]]; then
				started_at=""
			fi
			case "$status" in
			healthy | running) ;;
			exited | dead) failing+=("$svc ($status)") ;;
			unhealthy)
				if [[ -n "$started_at" ]]; then
					age=$(( $(date +%s) - $(date -d "$started_at" +%s 2>/dev/null || echo 0) ))
					if ((age < COLD_START_GRACE)); then
						pending+=("$svc (unhealthy, within cold-start grace)")
						continue
					fi
				fi
				failing+=("$svc ($status)")
				;;
			*) pending+=("$svc (${status:-unknown})") ;;
			esac
		done
		if ((${#failing[@]} == 0 && ${#pending[@]} == 0)); then
			return 0
		fi
		if ((${#failing[@]} > 0)); then
			warn "recovered service check failed: ${failing[*]}"
			return 1
		fi
		if ((SECONDS >= deadline)); then
			warn "recovered services did not become ready within ${HEALTH_TIMEOUT}s: ${pending[*]}"
			return 1
		fi
		sleep "$POLL_INTERVAL"
	done
}

# Write a temporary Compose override pinning the exact immutable `.Image` IDs
# captured before rollback so a rebuilt/moved mutable tag (such as :dev) cannot
# substitute different image contents on abort recovery. Requires a valid full
# 64-hex SHA-256 ID available locally for EVERY service in "$@" (no partial
# overrides) and fails closed on any temp-file or write failure.
prepare_recovery_override() {
	local svc img_id
	if [[ -n "$ROLLBACK_RECOVERY_OVERRIDE" ]]; then
		rm -f -- "$ROLLBACK_RECOVERY_OVERRIDE" 2>/dev/null || true
		ROLLBACK_RECOVERY_OVERRIDE=""
	fi
	if (($# == 0)); then
		warn "no services provided for rollback recovery override"
		return 1
	fi
	for svc in "$@"; do
		img_id="${ROLLBACK_ORIGINAL_IMAGE_ID[$svc]:-}"
		if ! is_immutable_image_id "$img_id"; then
			warn "missing valid immutable image ID for $svc; refusing unpinned rollback recovery"
			return 1
		fi
		if ! docker image inspect "$img_id" >/dev/null 2>&1; then
			warn "pinned immutable image ID $img_id for $svc is not available locally; refusing unpinned rollback recovery"
			return 1
		fi
	done
	ROLLBACK_RECOVERY_OVERRIDE="$(mktemp "${TMPDIR:-/tmp}/clanka-rollback-override.XXXXXX.yml")" || {
		warn "could not create rollback recovery override file"
		return 1
	}
	if ! (
		printf 'services:\n' || exit 1
		for svc in "$@"; do
			printf '  %s:\n    image: "%s"\n' "$svc" "${ROLLBACK_ORIGINAL_IMAGE_ID[$svc]}" || exit 1
		done
	) >"$ROLLBACK_RECOVERY_OVERRIDE"; then
		rm -f -- "$ROLLBACK_RECOVERY_OVERRIDE" 2>/dev/null || true
		ROLLBACK_RECOVERY_OVERRIDE=""
		warn "could not write rollback recovery override file"
		return 1
	fi
	if [[ ! -s "$ROLLBACK_RECOVERY_OVERRIDE" ]]; then
		rm -f -- "$ROLLBACK_RECOVERY_OVERRIDE" 2>/dev/null || true
		ROLLBACK_RECOVERY_OVERRIDE=""
		warn "rollback recovery override file is empty"
		return 1
	fi
}

# Restore the original Compose files, profiles, GIT_SHA, and captured image
# pins/tags before rollback recovery so Compose replays the exact source stack
# with --pull never. Fails closed if any base Compose file is missing or the
# override file cannot be created/written so recovery never launches unpinned
# mutable tags.
apply_original_rollback_env() {
	local var svc key f fpath
	for f in "${ROLLBACK_RECOVERY_BASE_FILES[@]}"; do
		if [[ "$f" == /* ]]; then
			fpath="$f"
		else
			fpath="$ROOT/$f"
		fi
		if [[ ! -f "$fpath" ]]; then
			warn "original Compose file missing for rollback recovery: $f"
			return 1
		fi
	done
	export_compose_files "${ROLLBACK_RECOVERY_BASE_FILES[@]}" || return 1
	if ((ROLLBACK_ORIGINAL_PROFILES_SET == 1)); then
		export COMPOSE_PROFILES="$ROLLBACK_ORIGINAL_PROFILES" || return 1
	else
		unset COMPOSE_PROFILES || return 1
	fi
	if ((ROLLBACK_ORIGINAL_GIT_SHA_SET == 1)); then
		export GIT_SHA="$ROLLBACK_ORIGINAL_GIT_SHA" || return 1
	elif [[ -n "$ROLLBACK_ORIGINAL_SHA" ]]; then
		export GIT_SHA="$ROLLBACK_ORIGINAL_SHA" || return 1
	else
		unset GIT_SHA || return 1
	fi
	while IFS= read -r var; do
		if [[ "$var" == CLANKA_TAG_* ]]; then
			unset "$var" || return 1
		fi
	done < <(compgen -e)
	if [[ -f "$ROOT/scripts/image-keys.py" ]]; then
		export_image_tags || return 1
		for svc in "$@"; do
			key="${KEY_OF[$svc]:-}"
			if [[ -n "$key" ]] && ! docker image inspect "clanka/$svc:key-$key" >/dev/null 2>&1; then
				var="$(tag_var "$svc")"
				if is_valid_shell_var "$var"; then
					unset "$var" || return 1
				fi
			fi
		done
	fi
	for svc in "$@"; do
		var="$(tag_var "$svc")"
		is_valid_shell_var "$var" || continue
		if [[ -n "${ROLLBACK_ORIGINAL_TAG[$svc]:-}" ]]; then
			export "$var=${ROLLBACK_ORIGINAL_TAG[$svc]}" || return 1
		elif [[ -z "${!var:-}" ]]; then
			if [[ -n "$ROLLBACK_ORIGINAL_SHA" ]] && docker image inspect "clanka/$svc:$ROLLBACK_ORIGINAL_SHA" >/dev/null 2>&1; then
				export "$var=$ROLLBACK_ORIGINAL_SHA" || return 1
			elif docker image inspect "clanka/$svc:dev" >/dev/null 2>&1; then
				export "$var=dev" || return 1
			fi
		fi
	done
	if ! prepare_recovery_override "$@"; then
		return 1
	fi
	if [[ -z "$ROLLBACK_RECOVERY_OVERRIDE" || ! -s "$ROLLBACK_RECOVERY_OVERRIDE" ]]; then
		warn "rollback recovery override is unavailable"
		return 1
	fi
	export_compose_files "${ROLLBACK_RECOVERY_BASE_FILES[@]}" "$ROLLBACK_RECOVERY_OVERRIDE" || return 1
}

# Reapply the original generation's shared dependency services (model services,
# core, web-search) onto their original networks (e.g. voice-models) using their
# pinned immutable image IDs and verify readiness before bringing audio owners back.
restore_staged_dependencies() {
	((ROLLBACK_UP_ATTEMPTED == 1 && ${#ROLLBACK_ORIGINAL_DEPS[@]} > 0)) || return 0
	if ! apply_original_rollback_env "${ROLLBACK_ORIGINAL_DEPS[@]}"; then
		warn "refusing to restore dependency services (${ROLLBACK_ORIGINAL_DEPS[*]}) without pinned immutable image IDs"
		return 1
	fi
	if ! docker compose up -d --no-build --pull never --remove-orphans=false --no-deps "${ROLLBACK_ORIGINAL_DEPS[@]}" >/dev/null 2>&1; then
		warn "could not restore original dependency services (${ROLLBACK_ORIGINAL_DEPS[*]}) after the aborted rollback"
		return 1
	fi
	if ! wait_for_recovered_services "${ROLLBACK_ORIGINAL_DEPS[@]}"; then
		return 1
	fi
	warn "restored original dependency services (${ROLLBACK_ORIGINAL_DEPS[*]}) after the aborted rollback"
	return 0
}

restart_rollback_stopped_containers() {
	local id assistant_ids assistant_clear=1 deps_ok=1
	if ((ROLLBACK_UP_ATTEMPTED == 1 && ROLLBACK_ASSISTANT_PREEXISTING == 0)); then
		# Any assistant container running now in THIS project was started by
		# this aborted rollback. Stop it even when no staged audio owner was
		# running, and fail closed before restarting staged owners if stopping
		# it fails.
		if ! assistant_ids="$(project_service_cids assistant)"; then
			warn "cannot inspect the legacy assistant; not restarting the audio owners the aborted rollback stopped"
			assistant_clear=0
		elif [[ -n "$assistant_ids" ]]; then
			# shellcheck disable=SC2086  # one container id per line
			if ! docker stop $assistant_ids >/dev/null 2>&1; then
				warn "could not stop the newly started legacy assistant; not restarting the audio owners the aborted rollback stopped (two owners must not fight for Pulse/BlueZ)"
				assistant_clear=0
			else
				warn "stopped the newly started legacy assistant after the aborted rollback"
			fi
		fi
	fi
	if ((ROLLBACK_UP_ATTEMPTED == 1 && ${#ROLLBACK_ORIGINAL_STOPPED_DEPS[@]} > 0)); then
		local stopped_svc stopped_cids
		for stopped_svc in "${ROLLBACK_ORIGINAL_STOPPED_DEPS[@]}"; do
			if stopped_cids="$(project_service_cids "$stopped_svc")" && [[ -n "$stopped_cids" ]]; then
				# shellcheck disable=SC2086  # one container id per line
				if docker stop $stopped_cids >/dev/null 2>&1; then
					warn "stopped newly started $stopped_svc after the aborted rollback (was originally stopped)"
				else
					warn "could not stop newly started $stopped_svc after the aborted rollback"
				fi
			fi
		done
	fi
	if ((ROLLBACK_UP_ATTEMPTED == 1 && ${#ROLLBACK_ORIGINAL_DEPS[@]} > 0)); then
		if ! restore_staged_dependencies; then
			deps_ok=0
		fi
	fi
	# Legacy-to-legacy rollback abort: if THIS project already had assistant
	# running beforehand, provisional `up` may have replaced it with the
	# rejected target SHA image. Reconcile assistant back to its pinned
	# immutable `.Image` ID after dependencies recover.
	if ((ROLLBACK_UP_ATTEMPTED == 1 && ROLLBACK_ORIGINAL_ASSISTANT_RUNNING == 1)); then
		if ((deps_ok == 0)); then
			warn "dependencies did not recover; not reconciling assistant onto disconnected services"
		elif ! apply_original_rollback_env assistant; then
			warn "refusing to reconcile assistant without its pinned immutable image ID"
		elif ! docker compose up -d --no-build --pull never --remove-orphans=false --no-deps assistant >/dev/null 2>&1; then
			warn "could not reconcile original assistant after the aborted rollback"
		elif wait_for_recovered_services assistant; then
			warn "reconciled original assistant after the aborted rollback"
		fi
	fi
	if ((${#ROLLBACK_STOPPED_CONTAINERS[@]} == 0 && ${#ROLLBACK_ORIGINAL_RUNNING_OWNERS[@]} == 0)); then
		return 0
	fi
	if ((ROLLBACK_ASSISTANT_PREEXISTING == 1)); then
		if assistant_container_present; then
			warn "the legacy assistant is running; not restarting the audio owners the aborted rollback stopped (two owners must not fight for Pulse/BlueZ)"
			return 0
		fi
	elif ((assistant_clear == 0)); then
		return 0
	fi
	if ((deps_ok == 0)); then
		warn "staged dependencies did not recover; not restarting stopped audio owners onto disconnected services"
		return 0
	fi
	if ((${#ROLLBACK_STOPPED_CONTAINERS[@]} > 0)); then
		for id in "${ROLLBACK_STOPPED_CONTAINERS[@]}"; do
			if docker start "$id" >/dev/null 2>&1; then
				warn "restarted $id after the aborted rollback"
			else
				warn "could not restart $id after the aborted rollback"
			fi
		done
		ROLLBACK_STOPPED_CONTAINERS=()
		return 0
	fi
	# Same-generation voice rollback (where the target also selected voice and
	# provisional `up` may have replaced voice/lights with the rejected target
	# image): reconcile the previously running audio owners back to their
	# pinned original images and verify readiness.
	if ((ROLLBACK_UP_ATTEMPTED == 1 && ${#ROLLBACK_ORIGINAL_RUNNING_OWNERS[@]} > 0)); then
		if ! apply_original_rollback_env "${ROLLBACK_ORIGINAL_RUNNING_OWNERS[@]}"; then
			warn "refusing to reconcile original audio owners (${ROLLBACK_ORIGINAL_RUNNING_OWNERS[*]}) without pinned immutable image IDs"
			return 0
		fi
		if ! docker compose up -d --no-build --pull never --remove-orphans=false --no-deps "${ROLLBACK_ORIGINAL_RUNNING_OWNERS[@]}" >/dev/null 2>&1; then
			warn "could not reconcile original audio owners (${ROLLBACK_ORIGINAL_RUNNING_OWNERS[*]}) after the aborted rollback"
			return 0
		fi
		if wait_for_recovered_services "${ROLLBACK_ORIGINAL_RUNNING_OWNERS[@]}"; then
			warn "reconciled original audio owners (${ROLLBACK_ORIGINAL_RUNNING_OWNERS[*]}) after the aborted rollback"
		fi
	fi
}

restore_rollback_head() {
	local status=$?
	if ((status != 0 && ROLLBACK_PENDING == 1)) && [[ -n "$ROLLBACK_ORIGINAL_REF" ]]; then
		if git checkout --quiet "$ROLLBACK_ORIGINAL_REF" 2>/dev/null; then
			restart_rollback_stopped_containers
		else
			warn "could not restore $ROLLBACK_ORIGINAL_REF after the aborted rollback"
		fi
	fi
	if [[ -n "$ROLLBACK_RECOVERY_OVERRIDE" ]]; then
		rm -f -- "$ROLLBACK_RECOVERY_OVERRIDE" 2>/dev/null || true
		ROLLBACK_RECOVERY_OVERRIDE=""
	fi
}
trap restore_rollback_head EXIT

# Return to the tracked branch after a detached rollback so a later plain
# deploy can pull again. Read-only on branches other than the checkout.
ensure_on_branch() {
	local branch default
	branch="$(git symbolic-ref --quiet --short HEAD || true)"
	if [[ -n "$branch" ]]; then
		return
	fi
	default="$(git symbolic-ref --quiet --short refs/remotes/origin/HEAD 2>/dev/null || true)"
	default="${default#origin/}"
	default="${default:-main}"
	log "detached HEAD; switching back to $default"
	if git show-ref --verify --quiet "refs/heads/$default"; then
		git checkout --quiet "$default"
	elif git show-ref --verify --quiet "refs/remotes/origin/$default"; then
		git checkout --quiet -b "$default" --track "origin/$default"
	else
		die "detached HEAD and no '$default' branch to return to"
	fi
}

require_clean_worktree() {
	local changes
	changes="$(git status --porcelain --untracked-files=normal)"
	if [[ -n "$changes" ]]; then
		printf '%s\n' "$changes" >&2
		die "refusing to deploy: working tree has local changes"
	fi
}

resolve_sha() {
	local ref=$1
	git rev-parse --verify --quiet "${ref}^{commit}" >/dev/null ||
		die "unknown commit: $ref"
	git rev-parse --short "${ref}^{commit}"
}

# Print the compose ps table and the logs of the services named in "$@".
diagnose() {
	local reason=$1
	shift
	printf 'deploy: error: %s\n' "$reason" >&2
	printf 'deploy: services: %s\n' "$*" >&2
	printf -- '--- docker compose ps ---\n' >&2
	docker compose ps >&2 || true
	local entry svc
	for entry in "$@"; do
		svc="${entry%% *}"
		printf -- '--- logs: %s ---\n' "$svc" >&2
		docker compose logs --tail=100 "$svc" >&2 || true
	done
}


# Warm-up preflight for host Pulse audio. Compose mounts the host Pulse socket
# as `${XDG_RUNTIME_DIR:-/run/user/1000}/pulse`; over an interactive SSH session
# the login manager sets XDG_RUNTIME_DIR, but the systemd timer unit runs with no
# session and (now) exports it explicitly. If the runtime dir or the Pulse native
# socket is missing, Docker creates an empty bind source and the assistant and
# Soloist go deaf — and /healthz never catches it. Warn rather than fail: a
# deploy that fails leaves the old (working) stack, but a deaf assistant is
# worse. Returning 0 keeps the deploy going; the caller decides success.
check_pulse() {
	local uid runtime cookie user
	uid="$(id -u 2>/dev/null || true)"
	uid="${uid:-1000}"
	runtime="${XDG_RUNTIME_DIR:-/run/user/$uid}"
	if [[ -S "$runtime/pulse/native" ]]; then
		cookie="$HOME/.config/pulse/cookie"
		if [[ ! -r "$cookie" ]]; then
			warn "Pulse cookie not readable at $cookie; the assistant may fail to authenticate to Pulse"
		fi
		return 0
	fi
	warn "Pulse native socket not found at $runtime/pulse/native"
	warn "the assistant and Soloist will mount an empty Pulse directory and have no audio."
	if [[ ! -d "/run/user/$uid" ]]; then
		user="$(id -un 2>/dev/null || echo "$uid")"
		warn "  /run/user/$uid is missing: the user's PipeWire session does not exist at boot."
		warn "  enable lingering so the session survives without a login:"
		warn "    sudo loginctl enable-linger $user"
	fi
	warn "  start PipeWire/Pulse for the deploy user, then re-run the deploy."
	return 0
}

# Wait for every service the active Compose profiles expect, not just the
# containers that happen to be running. `config --services` honours
# COMPOSE_PROFILES (so an inactive Spotify receiver is excluded), while
# `ps -a -q` still sees a container that exited or died immediately after
# `up`: `ps --services` omitted exactly those, which used to let a crash
# before the first poll advance the deployed SHA.
wait_for_health() {
	local services count start deadline svc cid cids status raw started_at age
	local -a service_list failing pending
	services="$(docker compose config --services 2>/dev/null)" ||
		die "could not list the expected services"
	[[ -n "$services" ]] || die "docker compose config reported no services"
	mapfile -t service_list <<<"$services"
	count=${#service_list[@]}

	log "waiting up to ${HEALTH_TIMEOUT}s for health checks on ${count} service(s)"
	start=$SECONDS
	deadline=$((SECONDS + HEALTH_TIMEOUT))
	while :; do
		failing=()
		pending=()
		for svc in "${service_list[@]}"; do
			cids="$(docker compose ps -a -q "$svc" 2>/dev/null)" ||
				die "could not inspect the $svc container"
			cid="$(head -n 1 <<<"$cids")"
			if [[ -z "$cid" ]]; then
				pending+=("$svc (no container)")
				continue
			fi
			# Read the health status and the container's start time in one
			# inspect so a slow cold start can be told apart from a crash-loop.
			raw="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}} {{.State.StartedAt}}{{else}}{{.State.Status}} {{.State.StartedAt}}{{end}}' "$cid" 2>/dev/null || echo missing)"
			status="${raw%% *}"
			started_at="${raw#* }"
			if [[ "$status" == "$started_at" ]]; then
				# No space: a bare token (e.g. "missing"). Treat start as unknown.
				started_at=""
			fi
			case "$status" in
			healthy | running) ;;
			exited | dead)
				# A crash-loop is a real failure, never inside the grace window.
				failing+=("$svc ($status)")
				;;
			unhealthy)
				if [[ -n "$started_at" ]]; then
					age=$(( $(date +%s) - $(date -d "$started_at" +%s 2>/dev/null || echo 0) ))
					if ((age < COLD_START_GRACE)); then
						log "$svc is unhealthy after ${age}s; still waiting (cold-start grace ${COLD_START_GRACE}s)"
						pending+=("$svc (unhealthy, within cold-start grace)")
						continue
					fi
				fi
				failing+=("$svc ($status)")
				;;
			*) pending+=("$svc (${status:-unknown})") ;;
			esac
		done

		if ((${#failing[@]} == 0 && ${#pending[@]} == 0)); then
			log "all ${count} service(s) healthy in $((SECONDS - start))s"
			return 0
		fi
		if ((${#failing[@]} > 0)); then
			diagnose "health check failed" "${failing[@]}"
			exit 1
		fi
		if ((SECONDS >= deadline)); then
			diagnose "health check wait did not pass within ${HEALTH_TIMEOUT}s" "${pending[@]}"
			exit 1
		fi
		sleep "$POLL_INTERVAL"
	done
}

# The Soloist receiver is opt-in: only provision and start it when a key is
# configured. A key is either imported via SOLOIST_API_KEY_FILE or already
# present in the private directory. The receiver sits behind the `spotify`
# Compose profile, so when no key is present the profile stays inactive and the
# rest of the stack deploys without it.
receiver_key_present() {
	[[ -n "${SOLOIST_API_KEY_FILE:-}" ]] && return 0
	local key="${SOLOIST_DIR:-$HOME/.cache/clanka/soloist}/api-key"
	[[ -s "$key" ]]
}

# Provision the receiver (and its private directories) on this host before
# Compose starts. Only called when a key is present; a rollback to a commit
# without the service is a no-op.
ensure_receiver() {
	local services
	services="$(docker compose config --services 2>/dev/null || true)"
	if ! grep -qx 'soloist' <<<"$services"; then
		return
	fi
	bash "$ROOT/scripts/soloist-setup.sh" ||
		die "could not prepare the Soloist receiver"
}

# Enabling the receiver must preserve profiles selected in the shell or .env
# (resolved through structured Compose JSON interpolation).
enable_receiver() {
	local profiles="${COMPOSE_PROFILES-}"
	if [[ ! -v COMPOSE_PROFILES ]]; then
		profiles="$(resolve_compose_env_profiles)"
	fi
	profiles="$(profiles_add "$profiles" spotify)"
	export COMPOSE_PROFILES="$profiles"
	ensure_receiver
}

# Content keys of this checkout, one per service that builds an image
# (scripts/image-keys.py). Filled by export_image_tags.
declare -A KEY_OF=()

# The Compose variable that names a service's image tag.
tag_var() {
	local svc=$1
	svc="${svc^^}"
	printf 'CLANKA_TAG_%s\n' "${svc//-/_}"
}

# Refuse if a DIFFERENT Compose project owns any conflicting Pulse or BlueZ
# service on this host (including same-service owners such as a foreign `voice`
# container during a voice rollback, or a foreign `lights`/`assistant` owner).
# Never stops another project's containers.
refuse_foreign_audio_owners() {
	local active=$1 svc projects proj
	[[ "$AUDIO_OWNER_SCOPE" == "host" ]] || return 0
	[[ -n "$ROLLBACK_PROJECT" ]] || resolve_rollback_project
	local -a check_svcs=()
	if grep -qx assistant <<<"$active"; then
		check_svcs=(assistant voice lights)
	else
		if grep -qx voice <<<"$active"; then
			check_svcs+=(voice assistant)
		fi
		if grep -qx lights <<<"$active"; then
			check_svcs+=(lights assistant)
		fi
	fi
	((${#check_svcs[@]} > 0)) || return 0
	for svc in "${check_svcs[@]}"; do
		projects="$(docker ps --filter "label=com.docker.compose.service=$svc" \
			--format '{{.Label "com.docker.compose.project"}}' 2>/dev/null)" ||
			die "cannot inspect running $svc containers"
		while IFS= read -r proj; do
			if [[ -n "$proj" && "$proj" != "$ROLLBACK_PROJECT" ]]; then
				die "another Compose project ($proj) owns $svc; stop it before proceeding"
			fi
		done <<<"$projects"
	done
}

# T-02 stages the Go voice bridge with docker-compose.voice.yml, which moves
# the legacy assistant to a non-default profile. A bare COMPOSE_PROFILES=voice
# would otherwise start both containers and race for the Pulse device. Fail
# before touching images or containers when both audio owners are active, or
# when another Compose project owns a conflicting Pulse/BlueZ service.
ensure_one_audio_owner() {
	local active running
	active="$(docker compose config --services 2>/dev/null)" || die "cannot resolve audio owners from Compose"
	refuse_foreign_audio_owners "$active"
	if [[ "$AUDIO_OWNER_SCOPE" == "project" ]]; then
		[[ -n "$ROLLBACK_PROJECT" ]] || resolve_rollback_project
		running="$(docker ps --filter "label=com.docker.compose.project=$ROLLBACK_PROJECT" --filter label=com.docker.compose.service --format '{{.Label "com.docker.compose.service"}}')" ||
			die "cannot inspect running audio owners"
	else
		running="$(docker ps --filter label=com.docker.compose.service --format '{{.Label "com.docker.compose.service"}}')" ||
			die "cannot inspect running audio owners"
	fi
	if grep -qx assistant <<<"$active" && grep -qx voice <<<"$active"; then
		die "assistant and voice are both active; stop one audio owner (use docker-compose.voice.yml for voice staging)"
	fi
	if { grep -qx assistant <<<"$active" && grep -qx voice <<<"$running"; } ||
		{ grep -qx voice <<<"$active" && grep -qx assistant <<<"$running"; }; then
		die "stop the running audio owner before switching services"
	fi
	# The legacy assistant and the resident lights service both operate BlueZ.
	if { grep -qx assistant <<<"$active" && grep -qx lights <<<"$active"$'\n'"$running"; } ||
		{ grep -qx lights <<<"$active" && grep -qx assistant <<<"$running"; }; then
		die "assistant and lights cannot share BlueZ; use docker-compose.voice.yml for staging"
	fi
}

# Tag every image by its content key instead of the commit: Compose recreates a
# container whenever its image reference changes, so a SHA tag restarted every
# service on every deploy. With CLANKA_TAG_<SERVICE>=key-<key> a commit
# that does not touch a service leaves that container (and its audio, its
# Spotify session, its warm model) running. If the keys cannot be computed the
# variables stay unset and Compose falls back to the SHA, as before.
export_image_tags() {
	local keys_out svc key var
	KEY_OF=()
	if ! keys_out="$(python3 -I "$ROOT/scripts/image-keys.py" 2>&1)"; then
		warn "could not compute image keys (${keys_out:-no output}); tagging by commit, so every service restarts"
		return 0
	fi
	while read -r svc key; do
		[[ -n "$svc" && -n "$key" ]] || continue
		KEY_OF[$svc]=$key
		var="$(tag_var "$svc")"
		if is_valid_shell_var "$var"; then
			export "$var=key-$key"
		fi
	done <<<"$keys_out"
}

# The tag Compose will run a service from: its key tag, or the SHA fallback.
run_ref() {
	local svc=$1 sha=$2
	if [[ -n "${KEY_OF[$svc]:-}" ]]; then
		printf 'clanka/%s:key-%s\n' "$svc" "${KEY_OF[$svc]}"
	else
		printf 'clanka/%s:%s\n' "$svc" "$sha"
	fi
}

# Make the image Compose will run exist for every active service that builds
# one. An image already on this host under its key is reused as is (no pull,
# no network). Otherwise it is pulled from the registry by its content key, and
# a service whose key is not published (CI still running, a Pi-only .env value,
# no network) is built here instead; a missing registry is never a failed
# deploy. Every image also gets clanka/<service>:<sha>, the per-commit ledger
# that rollback and prune-images.sh read.
prepare_images() {
	local sha=$1 svc ref target
	local -a active local_build=()
	mapfile -t active < <(docker compose config --services 2>/dev/null)
	((${#active[@]} > 0)) || die "could not list the compose services"

	if ((${#KEY_OF[@]} == 0)); then
		log "no image keys; building every image on this host"
		local_build=("${active[@]}")
	else
		for svc in "${active[@]}"; do
			# No build section: Compose pulls the service's own image.
			[[ -n "${KEY_OF[$svc]:-}" ]] || continue
			target="$(run_ref "$svc" "$sha")"
			if docker image inspect "$target" >/dev/null 2>&1; then
				log "reusing local $svc image (key-${KEY_OF[$svc]})"
				continue
			fi
			if [[ -z "$REGISTRY" ]]; then
				local_build+=("$svc")
				continue
			fi
			ref="$REGISTRY/$svc:key-${KEY_OF[$svc]}"
			if docker pull --quiet "$ref" >/dev/null 2>&1 && docker tag "$ref" "$target"; then
				# Drop the registry tag; the key and SHA tags keep the image.
				docker image rm "$ref" >/dev/null 2>&1 || true
				log "using published $svc image (key-${KEY_OF[$svc]})"
			else
				warn "no published $svc image for key-${KEY_OF[$svc]}; building it on this host"
				local_build+=("$svc")
			fi
		done
	fi

	if ((${#local_build[@]} > 0)); then
		log "building ${local_build[*]}"
		if ! docker compose build "${local_build[@]}"; then
			die "docker compose build failed"
		fi
	fi

	for svc in "${!KEY_OF[@]}"; do
		grep -qxF -- "$svc" <<<"$(printf '%s\n' "${active[@]}")" || continue
		docker tag "$(run_ref "$svc" "$sha")" "clanka/$svc:$sha" ||
			die "could not tag clanka/$svc:$sha"
	done
}

# A rollback to the legacy assistant generation must not start it beside a
# staged voice bridge or lights service: both own Pulse/BlueZ, and `up
# --remove-orphans` would otherwise fight over the devices. First refuse if a
# DIFFERENT Compose project owns voice or lights (never stop another project's
# containers), then stop only THIS project's staged containers when the target
# Compose file defines assistant and does not select voice. Every id is
# recorded before the stop so an aborted rollback can start it again.
stop_staged_audio_owners() {
	local active svc ids one
	active="$(docker compose config --services 2>/dev/null)" ||
		die "cannot resolve the rollback services"
	refuse_foreign_audio_owners "$active"
	grep -qx assistant <<<"$active" || return 0
	if grep -qx voice <<<"$active"; then
		return 0
	fi
	for svc in voice lights; do
		ids="$(project_service_cids "$svc")" ||
			die "cannot inspect running $svc containers"
		[[ -n "$ids" ]] || continue
		log "stopping staged $svc before the rollback"
		while IFS= read -r one; do
			[[ -n "$one" ]] && ROLLBACK_STOPPED_CONTAINERS+=("$one")
		done <<<"$ids"
		# shellcheck disable=SC2086  # one container id per line
		docker stop $ids >/dev/null || die "could not stop staged $svc"
	done
}

# Reclaim old SHA-tagged images after a healthy start. Best effort: a prune
# problem must never turn a good deployment into a failed one.
prune_old_images() {
	local sha=$1
	if ! GIT_SHA="$sha" bash "$ROOT/scripts/prune-images.sh"; then
		warn "image pruning failed; the deployment is still healthy"
	fi
}

# Post-deploy smoke turn: prove the stack answers through the shared pipeline.
# DEPLOY_SMOKE=0 is the only explicit opt-out. A silent skip (such as an older
# legacy smoke.sh when ASSISTANT_DASHBOARD_OWNER is unset) or a missing script
# during a rollback fails closed so staged containers are never pruned without
# verification.
run_smoke() {
	if [[ "${DEPLOY_SMOKE:-1}" == "0" ]]; then
		return 0
	fi
	local smoke_script="$ROOT/scripts/smoke.sh" smoke_out=""
	if [[ ! -f "$smoke_script" ]]; then
		if ((ROLLBACK_PENDING == 1)); then
			die "scripts/smoke.sh is missing at the rollback target; refusing to commit rollback without DEPLOY_SMOKE=0"
		fi
		warn "scripts/smoke.sh is missing; skipping smoke turn"
		return 0
	fi
	log "running post-deploy smoke turn"
	if ! smoke_out="$(bash "$smoke_script" 2>&1)"; then
		[[ -n "$smoke_out" ]] && printf '%s\n' "$smoke_out" >&2
		die "post-deploy smoke turn failed"
	fi
	[[ -n "$smoke_out" ]] && printf '%s\n' "$smoke_out"
	if grep -qE 'skipping smoke|ASSISTANT_DASHBOARD_OWNER is empty' <<<"$smoke_out"; then
		die "post-deploy smoke turn skipped without probing the target; configure the target smoke credentials or set DEPLOY_SMOKE=0 explicitly"
	fi
}

main() {
	local requested="" arg sha image missing branch upstream full_sha state_file tmp check_audio_owner=0
	for arg in "$@"; do
		case "$arg" in
		-h | --help)
			usage
			exit 0
			;;
		--check-audio-owner)
			check_audio_owner=1
			;;
		-*)
			usage >&2
			exit 2
			;;
		*)
			if [[ -n "$requested" ]]; then
				usage >&2
				die "at most one commit argument is supported"
			fi
			requested="$arg"
			;;
		esac
	done

	[[ "$HEALTH_TIMEOUT" =~ ^[0-9]+$ ]] ||
		die "DEPLOY_HEALTH_TIMEOUT must be a whole number of seconds"
	[[ "$POLL_INTERVAL" =~ ^[0-9]+([.][0-9]+)?$ ]] ||
		die "DEPLOY_POLL_INTERVAL must be a number of seconds"
	[[ "$COLD_START_GRACE" =~ ^[0-9]+$ ]] ||
		die "DEPLOY_COLD_START_GRACE must be a whole number of seconds"
	case "$AUDIO_OWNER_SCOPE" in
	host | project) ;;
	*) die "DEPLOY_AUDIO_OWNER_SCOPE must be 'host' or 'project', got '$AUDIO_OWNER_SCOPE'" ;;
	esac

	# Preflight the host Pulse socket before any build/start. A missing socket
	# only warns: a failed deploy leaves the old stack, but a deaf assistant is
	# worse, and /healthz does not depend on audio.
	check_pulse

	cd "$ROOT"
	command -v docker >/dev/null 2>&1 || die "docker is required"
	docker compose version >/dev/null 2>&1 ||
		die "the docker compose v2 plugin is required"

	# `make up`/`spotify-up` run this before `docker compose up`: refuse to
	# start the legacy assistant beside a running voice bridge or lights
	# service rather than letting both grab Pulse/BlueZ.
	if ((check_audio_owner == 1)); then
		ensure_one_audio_owner
		log "audio owner preflight passed"
		exit 0
	fi

	state_file="$(git rev-parse --git-path deployed-sha)"

	# Manual deploys, rollbacks and the watcher share the same stack.
	exec 8>"$(git rev-parse --git-path deploy.lock)"
	flock 8

	require_clean_worktree

	# Host-visible voice-sample bundles. Created before Compose so the bind
	# mount is owned by the deploy user rather than root; the directory is
	# gitignored because it holds the owner's recordings. A previous
	# `docker compose up` may have left it root-owned, which mkdir -p will not
	# repair, so fail with the exact remediation before any build runs.
	mkdir -p "$ROOT/exports"
	if [[ ! -w "$ROOT/exports" ]]; then
		die "exports is not writable (likely owned by root from a previous docker compose up); run: sudo chown -R $(id -u):$(id -g) exports"
	fi

	if [[ -n "$requested" ]]; then
		sha="$(resolve_sha "$requested")"
		log "rolling back to $sha"
		ROLLBACK_ORIGINAL_REF="$(git symbolic-ref --quiet --short HEAD || git rev-parse HEAD)"
		ROLLBACK_ORIGINAL_SHA="$(git rev-parse --short HEAD)"
		if [[ -v COMPOSE_PROFILES ]]; then
			ROLLBACK_CALLER_PROFILES_SET=1
			ROLLBACK_CALLER_PROFILES="$COMPOSE_PROFILES"
		else
			ROLLBACK_CALLER_PROFILES_SET=0
			ROLLBACK_CALLER_PROFILES=""
		fi
		ROLLBACK_AUTO_LIGHTS_PROFILE=0
		if [[ -v GIT_SHA ]]; then
			ROLLBACK_ORIGINAL_GIT_SHA_SET=1
			ROLLBACK_ORIGINAL_GIT_SHA="$GIT_SHA"
		else
			ROLLBACK_ORIGINAL_GIT_SHA_SET=0
			ROLLBACK_ORIGINAL_GIT_SHA=""
		fi
		resolve_rollback_project
		# Detect the active source Compose file set and staged lights profile
		# before checkout. When staging ran with docker-compose.voice.yml or
		# `COMPOSE_PROFILES=lights` for that command only, preserve both for
		# source inventory, compatible targets, and abort recovery without
		# masking unrelated profiles (e.g. `spotify`) from `.env`.
		local voice_cids lights_cids core_cids core_cfg compose_file compose_sep root_env_json
		local -a source_files=()
		root_env_json="$(probe_compose_env)"
		compose_file="$(json_probe_env_key COMPOSE_FILE <<<"$root_env_json")" ||
			die "cannot parse Compose environment JSON for COMPOSE_FILE"
		compose_sep="$(json_probe_env_key COMPOSE_PATH_SEPARATOR <<<"$root_env_json")" ||
			die "cannot parse Compose environment JSON for COMPOSE_PATH_SEPARATOR"
		if [[ -n "$compose_file" ]]; then
			split_compose_files "$compose_file" "${compose_sep:-:}" source_files
		elif [[ -f "$ROOT/docker-compose.voice.yml" ]]; then
			voice_cids="$(project_service_cids voice)" ||
				die "cannot inspect running voice container before rollback"
			if [[ -n "$voice_cids" ]]; then
				source_files=("$ROOT/docker-compose.yml" "$ROOT/docker-compose.voice.yml")
			else
				core_cids="$(project_service_cids core)" ||
					die "cannot inspect running core container before rollback"
				if [[ -n "$core_cids" ]]; then
					core_cfg="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "${core_cids%%$'\n'*}" 2>/dev/null || true)"
					if [[ "$core_cfg" == *docker-compose.voice.yml* ]]; then
						source_files=("$ROOT/docker-compose.yml" "$ROOT/docker-compose.voice.yml")
					fi
				fi
			fi
		fi
		if ((${#source_files[@]} > 0)); then
			ROLLBACK_RECOVERY_BASE_FILES=("${source_files[@]}")
			if [[ -z "$compose_file" ]]; then
				export_compose_files "${source_files[@]}"
			fi
		else
			resolve_default_rollback_files ||
				die "cannot locate default Compose file before rollback"
		fi
		if ((ROLLBACK_CALLER_PROFILES_SET == 1)); then
			ROLLBACK_EFFECTIVE_PROFILES="$ROLLBACK_CALLER_PROFILES"
		else
			ROLLBACK_EFFECTIVE_PROFILES="$(resolve_compose_env_profiles)"
		fi
		ROLLBACK_ORIGINAL_PROFILES_SET=$ROLLBACK_CALLER_PROFILES_SET
		ROLLBACK_ORIGINAL_PROFILES="$ROLLBACK_EFFECTIVE_PROFILES"
		lights_cids="$(project_service_cids lights)" ||
			die "cannot inspect running lights container before rollback"
		if [[ -n "$lights_cids" ]] && ! profiles_has "$ROLLBACK_EFFECTIVE_PROFILES" lights; then
			ROLLBACK_ORIGINAL_PROFILES_SET=1
			ROLLBACK_ORIGINAL_PROFILES="$(profiles_add "$ROLLBACK_EFFECTIVE_PROFILES" lights)"
			ROLLBACK_AUTO_LIGHTS_PROFILE=1
			export COMPOSE_PROFILES="$ROLLBACK_ORIGINAL_PROFILES"
		fi
		# Require a valid pre-rollback service inventory before checking out
		# or stopping any audio owner so an unreadable Compose config cannot
		# bypass recovery on abort. Dynamically inventory EVERY service
		# defined across all profiles in the source Compose stack (not a
		# hardcoded subset): every originally running non-owner service enters
		# ROLLBACK_ORIGINAL_DEPS with a validated 64-hex SHA-256 `.Image` pin,
		# and every originally stopped service enters
		# ROLLBACK_ORIGINAL_STOPPED_DEPS so abort leaves it stopped.
		local orig_services orig_all_services dep_svc running_cids running_cid tag_env
		orig_services="$(docker compose config --services 2>/dev/null)" ||
			die "cannot resolve current services before rollback"
		[[ -n "$orig_services" ]] ||
			die "docker compose config reported no services before rollback"
		orig_all_services="$(docker compose --profile '*' config --services 2>/dev/null)" ||
			die "cannot resolve all current services before rollback"
		[[ -n "$orig_all_services" ]] ||
			die "docker compose config --profile '*' reported no services before rollback"
		ROLLBACK_ORIGINAL_DEPS=()
		ROLLBACK_ORIGINAL_STOPPED_DEPS=()
		ROLLBACK_ORIGINAL_RUNNING_OWNERS=()
		ROLLBACK_ORIGINAL_ASSISTANT_RUNNING=0
		ROLLBACK_ORIGINAL_TAG=()
		ROLLBACK_ORIGINAL_IMAGE_ID=()
		while IFS= read -r dep_svc; do
			[[ -n "$dep_svc" ]] || continue
			case "$dep_svc" in
			assistant | voice | lights) continue ;;
			esac
			running_cids="$(project_service_cids "$dep_svc")" ||
				die "cannot inspect running $dep_svc container before rollback"
			running_cid="${running_cids%%$'\n'*}"
			if [[ -n "$running_cid" ]]; then
				if ! array_contains "$dep_svc" "${ROLLBACK_ORIGINAL_DEPS[@]}"; then
					ROLLBACK_ORIGINAL_DEPS+=("$dep_svc")
				fi
				capture_rollback_service_image "$dep_svc" "$running_cid"
				if [[ -z "${ROLLBACK_ORIGINAL_TAG[$dep_svc]:-}" ]]; then
					tag_env="$(tag_var "$dep_svc")"
					if is_valid_shell_var "$tag_env" && [[ -n "${!tag_env:-}" ]]; then
						ROLLBACK_ORIGINAL_TAG[$dep_svc]="${!tag_env}"
					fi
				fi
			elif ! array_contains "$dep_svc" "${ROLLBACK_ORIGINAL_STOPPED_DEPS[@]}"; then
				ROLLBACK_ORIGINAL_STOPPED_DEPS+=("$dep_svc")
			fi
		done <<<"$orig_all_services"
		for dep_svc in assistant voice lights; do
			running_cids="$(project_service_cids "$dep_svc")" ||
				die "cannot inspect running $dep_svc container before rollback"
			running_cid="${running_cids%%$'\n'*}"
			if [[ -n "$running_cid" ]]; then
				if [[ "$dep_svc" == "assistant" ]]; then
					ROLLBACK_ORIGINAL_ASSISTANT_RUNNING=1
				else
					ROLLBACK_ORIGINAL_RUNNING_OWNERS+=("$dep_svc")
				fi
				capture_rollback_service_image "$dep_svc" "$running_cid"
			elif [[ "$dep_svc" != "assistant" ]]; then
				if ! array_contains "$dep_svc" "${ROLLBACK_ORIGINAL_STOPPED_DEPS[@]}"; then
					ROLLBACK_ORIGINAL_STOPPED_DEPS+=("$dep_svc")
				fi
			fi
			if [[ -z "${ROLLBACK_ORIGINAL_TAG[$dep_svc]:-}" ]]; then
				tag_env="$(tag_var "$dep_svc")"
				if is_valid_shell_var "$tag_env" && [[ -n "${!tag_env:-}" ]]; then
					ROLLBACK_ORIGINAL_TAG[$dep_svc]="${!tag_env}"
				fi
			fi
		done
		git checkout --quiet --detach "$requested" ||
			die "could not check out $requested"
		ROLLBACK_PENDING=1
		# Resolve target Compose files independently of the source commit: keep
		# docker-compose.voice.yml when the target revision has it (same-
		# generation voice rollback), and drop it cleanly when rolling back to
		# a legacy commit whose tree predates the overlay.
		if ((${#source_files[@]} > 0)); then
			local f fpath
			local -a target_files=()
			for f in "${source_files[@]}"; do
				if [[ "$f" == /* ]]; then
					fpath="$f"
				else
					fpath="$ROOT/$f"
				fi
				if [[ -f "$fpath" ]]; then
					target_files+=("$f")
				elif [[ "$(basename "$fpath")" == "docker-compose.voice.yml" ]]; then
					continue
				else
					die "Compose file not found at $requested: $f"
				fi
			done
			((${#target_files[@]} > 0)) || die "no valid Compose file resolved at $requested"
			export_compose_files "${target_files[@]}"
		fi
		# Align `lights` in the target's effective Compose profiles:
		# - If the target selects legacy `assistant`, explicitly remove `lights`
		#   from the effective profile list (exporting COMPOSE_PROFILES even
		#   when empty so `.env` cannot re-enable `lights`) while preserving all
		#   unrelated profiles (such as `spotify`).
		# - Otherwise, if `lights` was auto-detected and the target predates
		#   `lights`, drop the auto-added `lights` profile while preserving all
		#   other profiles.
		if profiles_has "$ROLLBACK_ORIGINAL_PROFILES" lights; then
			local target_without_lights target_all_services target_base_services
			target_without_lights="$(profiles_remove "$ROLLBACK_ORIGINAL_PROFILES" lights)"
			target_all_services="$(docker compose --profile '*' config --services 2>/dev/null)" ||
				die "cannot resolve target services at $requested"
			target_base_services="$(COMPOSE_PROFILES="$target_without_lights" docker compose config --services 2>/dev/null)" ||
				die "cannot resolve target services at $requested"
			if grep -qx assistant <<<"$target_base_services"; then
				export COMPOSE_PROFILES="$target_without_lights"
			elif ! grep -qx lights <<<"$target_all_services" && ((ROLLBACK_AUTO_LIGHTS_PROFILE == 1)); then
				if ((ROLLBACK_CALLER_PROFILES_SET == 1)); then
					export COMPOSE_PROFILES="$ROLLBACK_CALLER_PROFILES"
				else
					unset COMPOSE_PROFILES
				fi
			fi
		fi
		full_sha="$(git rev-parse HEAD)"
		sha="$(git rev-parse --short HEAD)"
		export GIT_SHA="$sha"

		# A rollback runs the historical SHA images directly. A content-key
		# tag computed from the CURRENT .env would either pull a newer key
		# image or retag a historical SHA image onto a current key, so every
		# CLANKA_TAG_* variable is cleared and Compose resolves each service to
		# clanka/<service>:$sha.
		while IFS= read -r var; do
			[[ "$var" == CLANKA_TAG_* ]] && unset "$var"
		done < <(compgen -e)
		log "reusing the images deployed for $sha"

		# Resolve the receiver profile and validate its prerequisites BEFORE
		# the image check and before anything is stopped. The spotify profile
		# (enabled when a receiver key is present) adds the spotify rollback
		# image, so that image must be validated too, and a receiver setup
		# failure must abort before the working audio stack is touched. The
		# setup only provisions host files; it starts no container.
		if receiver_key_present; then
			enable_receiver
		fi

		# Fail before touching containers when a rollback image is absent.
		image=""
		missing=0
		while IFS= read -r image; do
			[[ -n "$image" ]] || continue
			if ! docker image inspect "$image" >/dev/null 2>&1; then
				printf 'deploy: error: missing image %s; build that commit on this host first\n' "$image" >&2
				missing=1
			fi
		done <<<"$(docker compose config --images)"
		((missing == 0)) || die "rollback images are missing for $sha"

		# Verify every target active service is provably recoverable BEFORE
		# stopping any container or running provisional `up`:
		# - Any target service absent from the source Compose configuration
		#   (target-only) that is already running in THIS project cannot be
		#   restored from the source stack if provisional `up` replaces it ->
		#   refuse immediately before touching containers.
		# - Any target-only service that is NOT running is recorded in
		#   ROLLBACK_ORIGINAL_STOPPED_DEPS so abort stops it if provisional
		#   `up` starts it.
		local target_active_services target_svc target_cids
		target_active_services="$(docker compose config --services 2>/dev/null)" ||
			die "cannot resolve target services before rollback"
		while IFS= read -r target_svc; do
			[[ -n "$target_svc" ]] || continue
			if grep -qxF -- "$target_svc" <<<"$orig_all_services"; then
				continue
			fi
			target_cids="$(project_service_cids "$target_svc")" ||
				die "cannot inspect running $target_svc container before rollback"
			if [[ -n "$target_cids" ]]; then
				die "refusing rollback: target-only service $target_svc is already running in $ROLLBACK_PROJECT and cannot be restored from the source Compose configuration; stop it first"
			fi
			if [[ "$target_svc" != "assistant" ]] &&
				! array_contains "$target_svc" "${ROLLBACK_ORIGINAL_STOPPED_DEPS[@]}"; then
				ROLLBACK_ORIGINAL_STOPPED_DEPS+=("$target_svc")
			fi
		done <<<"$target_active_services"
		# The newer generation's staged audio owners must release Pulse/BlueZ
		# before the legacy assistant starts. Probe whether assistant is already
		# running in THIS project first, and fail closed before stopping
		# anything if the probe fails.
		local preexisting_assistant=""
		if ! preexisting_assistant="$(project_service_cids assistant)"; then
			die "cannot inspect running assistant containers before rollback"
		fi
		if [[ -n "$preexisting_assistant" ]]; then
			ROLLBACK_ASSISTANT_PREEXISTING=1
		else
			ROLLBACK_ASSISTANT_PREEXISTING=0
		fi
		stop_staged_audio_owners
		ensure_one_audio_owner
		# Pass --remove-orphans=false explicitly (overriding any
		# COMPOSE_REMOVE_ORPHANS=1 in the environment) until health and smoke
		# both pass so the stopped staged containers stay intact and
		# restartable if the rollback aborts.
		ROLLBACK_UP_ATTEMPTED=1
		if ! docker compose up -d --no-build --remove-orphans=false; then
			printf -- '--- docker compose ps ---\n' >&2
			docker compose ps >&2 || true
			die "docker compose up failed"
		fi
	else
		ensure_on_branch
		if [[ -n "${DEPLOY_EXPECTED_SHA:-}" ]]; then
			[[ "$DEPLOY_EXPECTED_SHA" =~ ^[0-9a-f]{40}$ ]] || die "approved SHA must be a full commit SHA"
			upstream="$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)"
			[[ "$upstream" == origin/main ]] || die "approved deploy requires tracking origin/main"
			git merge-base --is-ancestor HEAD "$DEPLOY_EXPECTED_SHA" || die "checkout cannot fast-forward to approved SHA"
			git merge-base --is-ancestor "$DEPLOY_EXPECTED_SHA" origin/main || die "approved SHA is not on origin/main"
			git merge --ff-only "$DEPLOY_EXPECTED_SHA" || die "could not fast-forward to approved SHA"
			[[ "$(git rev-parse HEAD)" == "$DEPLOY_EXPECTED_SHA" ]] || die "checkout does not match approved SHA"
		else
			git pull --ff-only || die "git pull --ff-only failed (local changes or diverged history)"
		fi
		# A pull on a branch that is ahead of its upstream says "Already up to
		# date" without moving HEAD. Building that commit would deploy work
		# that exists only on this host, so refuse it here too.
		branch="$(git symbolic-ref --quiet --short HEAD || true)"
		if [[ -n "$branch" ]]; then
			upstream="$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)"
			if [[ -n "$upstream" ]] && ! git merge-base --is-ancestor HEAD '@{u}'; then
				die "refusing to deploy: $branch has commits that are not on $upstream; push or reset first"
			fi
		fi
		full_sha="$(git rev-parse HEAD)"
		sha="$(git rev-parse --short HEAD)"
		export GIT_SHA="$sha"
		if receiver_key_present; then
			enable_receiver
		fi
		ensure_one_audio_owner
		export_image_tags
		prepare_images "$sha"
		log "starting $sha; services whose image and config are unchanged keep running"
		if ! docker compose up -d --no-build --remove-orphans; then
			printf -- '--- docker compose ps ---\n' >&2
			docker compose ps >&2 || true
			die "docker compose up failed"
		fi
	fi

	wait_for_health
	run_smoke
	if ((ROLLBACK_PENDING == 1)); then
		# The rolled-back generation is healthy and passed smoke; commit to
		# it and prune obsolete orphan containers from the newer generation.
		ROLLBACK_PENDING=0
		ROLLBACK_STOPPED_CONTAINERS=()
		if ! docker compose up -d --no-build --remove-orphans; then
			warn "rollback is healthy, but removing obsolete orphan containers failed"
		fi
	fi
	# Publish the selected commit only after both post-start checks succeed.
	tmp="$(mktemp "$state_file.XXXXXX")"
	printf '%s\n' "$full_sha" >"$tmp"
	mv -f "$tmp" "$state_file"
	log "deployed $sha"
	prune_old_images "$sha"
}

main "$@"
