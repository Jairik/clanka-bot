#!/usr/bin/env bash
# Black-box tests for scripts/deploy.sh.
#
# Docker is a test double on PATH; git is real. Each case gets a scratch repo
# (with a bare "origin" so `git pull --ff-only` is meaningful) and a scripted
# Docker state, so the tests exercise the deploy CLI's observable behaviour:
# refusals, tagging, build vs rollback, bounded health waits and diagnostics.
set -uo pipefail

TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TESTS_DIR/../.." && pwd)"
DEPLOY_SRC="$REPO_ROOT/scripts/deploy.sh"
MAKE_SRC="$REPO_ROOT/Makefile"

TMP_BASE="${TMPDIR:-/tmp/opencode}"
mkdir -p "$TMP_BASE"
TMP="$(mktemp -d "$TMP_BASE/deploy-test.XXXXXX")"
STUB_BIN="$TMP/bin"
mkdir -p "$STUB_BIN"
trap 'rm -rf "$TMP"' EXIT

PASS=0
FAIL=0
STATUS=0
OUT=""
SCENARIO=""

pass() { PASS=$((PASS + 1)); }

fail() {
	FAIL=$((FAIL + 1))
	printf 'FAIL: %s\n' "$*"
	if [[ -f "$OUT" ]]; then
		printf -- '--- output ---\n'
		tail -n 25 "$OUT"
		printf -- '--------------\n'
	fi
}

write_docker_stub() {
	cat >"$STUB_BIN/docker" <<'STUB'
#!/usr/bin/env bash
# Scripted Docker CLI for the deploy tests.
set -uo pipefail
dir="${STUB_DOCKER_DIR:?STUB_DOCKER_DIR is required}"
printf 'docker %s\n' "$*" >>"$dir/calls"
printf 'GIT_SHA=%s\nDOCKER_DEFAULT_PLATFORM=%s\nCOMPOSE_PROJECT_NAME=%s\nCOMPOSE_PROFILES=%s\nCLANKA_TAG_ASSISTANT=%s\n' \
	"${GIT_SHA-}" "${DOCKER_DEFAULT_PLATFORM-}" "${COMPOSE_PROJECT_NAME-}" "${COMPOSE_PROFILES-}" "${CLANKA_TAG_ASSISTANT-}" >>"$dir/env"

cmd="${1:-}"
shift || true
case "$cmd" in
compose)
	# Global flags before the subcommand (image-keys.py passes --profile;
	# resolve_compose_env_profiles passes -f <file>... -f -).
	profile_all=0
	probe_stdin=0
	probe_first_file=""
	while [[ "${1:-}" == --profile || "${1:-}" == --env-file || "${1:-}" == --project-directory || "${1:-}" == -f ]]; do
		if [[ "${1:-}" == --profile && "${2:-}" == "*" ]]; then
			profile_all=1
		elif [[ "${1:-}" == -f && "${2:-}" == "-" ]]; then
			probe_stdin=1
		elif [[ "${1:-}" == -f && -z "$probe_first_file" ]]; then
			probe_first_file="$2"
		fi
		shift 2
	done
	sub="${1:-}"
	shift || true
	case "$sub" in
	version) echo "Docker Compose version v2.test" ;;
	config)
		case "${1:-}" in
		--services)
			if [[ -f "$dir/config-services-fails" ]]; then
				echo "compose config error" >&2
				exit 1
			fi
			# config --services honours effective COMPOSE_PROFILES (process
			# env overrides compose-environment/.env, with trimmed entries
			# matching Compose): a service in inactive-services is inactive, a
			# lights-profile service requires `lights` (or --profile '*'), and
			# a spotify-profile service requires `spotify` (or --profile '*').
			eff_profiles="${COMPOSE_PROFILES-}"
			if [[ ! -v COMPOSE_PROFILES && -f "$dir/compose-environment" ]]; then
				eff_profiles="$(python3 -I -c '
import re, sys
lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
key_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
found = ""
i = 0
while i < len(lines):
    if lines[i].startswith("COMPOSE_PROFILES="):
        parts = [lines[i][len("COMPOSE_PROFILES="):]]
        i += 1
        while i < len(lines) and not key_re.match(lines[i]):
            parts.append(lines[i])
            i += 1
        found = "\n".join(parts)
        continue
    i += 1
sys.stdout.write(found)
' "$dir/compose-environment")"
			fi
			eff_norm="$(python3 -I -c 'import sys; print(",".join(p.strip() for p in sys.argv[1].split(",") if p.strip()))' "$eff_profiles")"
			if [[ -f "$dir/inactive-services" ]]; then
				grep -vxF -f "$dir/inactive-services" "$dir/services"
			else
				head_sha="$(git rev-parse --short HEAD 2>/dev/null || true)"
				if [[ -n "$head_sha" && -f "$dir/services-at-$head_sha" ]]; then
					svc_out="$(cat "$dir/services-at-$head_sha")"
				else
					svc_out="$(cat "$dir/services")"
				fi
				if [[ -f "$dir/lights-profile-service" && "$profile_all" -eq 0 ]] && [[ ",${eff_norm}," != *,lights,* ]]; then
					svc_out="$(grep -vxF "lights" <<<"$svc_out" || true)"
				fi
				if [[ -f "$dir/spotify-profile-service" && "$profile_all" -eq 0 ]] && [[ ",${eff_norm}," != *,spotify,* ]]; then
					svc_out="$(grep -vxF "soloist" <<<"$svc_out" || true)"
				fi
				printf '%s\n' "$svc_out"
			fi
			;;
		--images)
			# config --images honours the effective profiles: a ref listed in
			# spotify-images is defined but not active until spotify is.
			eff_profiles="${COMPOSE_PROFILES-}"
			if [[ ! -v COMPOSE_PROFILES && -f "$dir/compose-environment" ]]; then
				eff_profiles="$(python3 -I -c '
import re, sys
lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
key_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
found = ""
i = 0
while i < len(lines):
    if lines[i].startswith("COMPOSE_PROFILES="):
        parts = [lines[i][len("COMPOSE_PROFILES="):]]
        i += 1
        while i < len(lines) and not key_re.match(lines[i]):
            parts.append(lines[i])
            i += 1
        found = "\n".join(parts)
        continue
    i += 1
sys.stdout.write(found)
' "$dir/compose-environment")"
			fi
			eff_norm="$(python3 -I -c 'import sys; print(",".join(p.strip() for p in sys.argv[1].split(",") if p.strip()))' "$eff_profiles")"
			if [[ -f "$dir/spotify-images" ]] && [[ ",${eff_norm}," != *,spotify,* ]]; then
				grep -vxF -f "$dir/spotify-images" "$dir/images"
			else
				cat "$dir/images"
			fi
			;;
		--environment) cat "$dir/compose-environment" 2>/dev/null || true ;;
		--format)
			if [[ "$probe_stdin" -eq 1 ]]; then
				printf '%s\n' "$probe_first_file" >>"$dir/probe-first-files"
				python3 -I - "$dir" "$probe_first_file" <<'PY'
import json, os, re, sys
d, first_file = sys.argv[1], sys.argv[2]

def read_env_file(path):
    out = {}
    if not path or not os.path.isfile(path):
        return out
    lines = open(path, encoding="utf-8").read().splitlines()
    key_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
    i = 0
    while i < len(lines):
        m = key_re.match(lines[i])
        if m:
            k, _, v = lines[i].partition("=")
            parts = [v]
            i += 1
            while i < len(lines) and not key_re.match(lines[i]):
                parts.append(lines[i])
                i += 1
            out[k] = "\n".join(parts).strip().strip('"').strip("'")
            continue
        i += 1
    return out

# Mirror Compose precedence: process env > root .env > first-file-dir .env >
# test compose-environment fixture.
root_env = read_env_file(os.path.join(os.getcwd(), ".env"))
sub_env = {}
if first_file:
    fpath = first_file if os.path.isabs(first_file) else os.path.join(os.getcwd(), first_file)
    sub_env = read_env_file(os.path.join(os.path.dirname(fpath), ".env"))
fix_env = read_env_file(os.path.join(d, "compose-environment"))

def get_val(key, unset_default=""):
    if key in os.environ:
        return os.environ[key]
    if key in root_env:
        return root_env[key]
    if key in sub_env:
        return sub_env[key]
    if key == "COMPOSE_PROFILES" and os.path.isfile(os.path.join(d, "compose-profiles-env")):
        return open(os.path.join(d, "compose-profiles-env"), encoding="utf-8").read()
    if key in fix_env:
        return fix_env[key]
    return unset_default

print(json.dumps({"services": {"_clanka_env_probe": {"environment": {
    "COMPOSE_FILE": get_val("COMPOSE_FILE"),
    "COMPOSE_PATH_SEPARATOR": get_val("COMPOSE_PATH_SEPARATOR"),
    "COMPOSE_PROFILES": get_val("COMPOSE_PROFILES"),
    "COMPOSE_PROFILES_SET": "1" if get_val("COMPOSE_PROFILES", None) is not None else "",
}}}}))
PY
			else
				cat "$dir/config.json" 2>/dev/null || echo '{"services":{}}'
			fi
			;;
		*) echo "services: {}" ;;
		esac
		;;
	ps)
		all=0
		quiet=0
		services=0
		svc=""
		for arg in "$@"; do
			case "$arg" in
			-a | --all) all=1 ;;
			-q) quiet=1 ;;
			--services) services=1 ;;
			-*) ;;
			*) svc="$arg" ;;
			esac
		done
		if [[ "$services" -eq 1 ]]; then
			# Only running, defined services: `docker compose ps --services`
			# drops orphans (not in the current compose) and profiled
			# services that were not started because their profile is
			# inactive. Model that as the intersection of the container
			# set with the service set.
			grep -xF -f "$dir/services" "$dir/containers" 2>/dev/null || true
		elif [[ "$quiet" -eq 1 && -n "$svc" ]]; then
			# `ps -a -q` also sees a container that exited right after up.
			if grep -qxF "$svc" "$dir/containers" 2>/dev/null ||
				{ [[ "$all" -eq 1 ]] && grep -qxF "$svc" "$dir/all-containers" 2>/dev/null; }; then
				echo "cid-$svc"
			fi
		else
			echo "stub compose ps"
		fi
		;;

	up)
		if [[ " $* " == *" --no-deps "* ]]; then
			{
				printf 'up-args=%s\n' "$*"
				env | grep -E '^(GIT_SHA|COMPOSE_FILE|COMPOSE_PROFILES|CLANKA_TAG_[A-Z0-9_]+)=' | sort || true
			} >>"$dir/recovery-up-env"
			if [[ -f "$dir/recovery-real-docker" && ! -e "$dir/recovery-config" ]]; then
				# Check the same Compose environment and files the recovery up receives.
				"$(cat "$dir/recovery-real-docker")" compose config --format json >"$dir/recovery-config" || exit 1
			fi
			if [[ -n "${COMPOSE_FILE:-}" ]]; then
				python3 -I -c '
# Read the same full separator Compose uses.
import os
from pathlib import Path
for entry in os.environ["COMPOSE_FILE"].split(os.environ.get("COMPOSE_PATH_SEPARATOR") or ":"):
    path = Path(entry)
    if path.name.startswith("clanka-rollback-override") and path.is_file():
        print(path.read_text(), end="")
' >>"$dir/recovery-override-snapshot"
			fi
		fi
		if [[ -f "$dir/remove-orphans-deletes-staged" ]]; then
			if [[ " $* " == *" --remove-orphans "* ]] ||
				{ [[ "${COMPOSE_REMOVE_ORPHANS:-}" == "1" ]] && [[ " $* " != *" --remove-orphans=false "* ]]; }; then
				printf 'voice\nlights\n' >>"$dir/removed-containers"
			fi
		fi
		if [[ -f "$dir/up-starts-assistant" && " $* " != *" --no-deps "* ]]; then
			echo "assistant" >>"$dir/running"
		fi
		if [[ -f "$dir/up-starts-services" && " $* " != *" --no-deps "* ]]; then
			cat "$dir/up-starts-services" >>"$dir/running"
		fi
		if [[ -f "$dir/up-removes-image" && " $* " != *" --no-deps "* ]]; then
			cat "$dir/up-removes-image" >>"$dir/images-missing"
		fi
		if [[ -f "$dir/up-fails" ]] ||
			{ [[ -f "$dir/recovery-up-fails" ]] && [[ " $* " == *" --no-deps "* ]]; }; then
			echo "stub compose up failed" >&2
			exit 1
		fi
		echo "stub compose up ok"
		;;
	logs)
		if [[ "${1:-}" == --tail=* ]]; then shift; fi
		echo "stub logs for ${1:-unknown}"
		;;
	*) echo "stub compose $sub" ;;
	esac
	;;
inspect)
	for last; do :; done
	if [[ " $* " == *"{{.Image}}"* ]]; then
		if [[ -f "$dir/image-id-inspect-fails" ]]; then
			echo "Error response from daemon: no such container" >&2
			exit 1
		fi
		if [[ -f "$dir/container-image-ids/$last" ]]; then
			cat "$dir/container-image-ids/$last"
			exit 0
		fi
		echo "sha256:0000000000000000000000000000000000000000000000000000000000000000"
		exit 0
	fi
	if [[ " $* " == *"{{.Config.Image}}"* ]]; then
		if [[ -f "$dir/container-images/$last" ]]; then
			cat "$dir/container-images/$last"
			exit 0
		fi
		echo "healthy"
		exit 0
	fi
	if [[ " $* " == *"com.docker.compose.project.config_files"* ]]; then
		if [[ -f "$dir/container-config-files/$last" ]]; then
			cat "$dir/container-config-files/$last"
			exit 0
		fi
		echo ""
		exit 0
	fi
	# Per-cid call counter so a fixture can flip a service's status after the
	# first poll (e.g. an assistant that becomes healthy once it has warmed up).
	cfile="$dir/inspect-count/$last"
	mkdir -p "$dir/inspect-count"
	cnt=$(cat "$cfile" 2>/dev/null || echo 0)
	cnt=$((cnt + 1))
	echo "$cnt" >"$cfile"
	if [[ -f "$dir/flip/$last" ]]; then
		after=$(cat "$dir/flip-after/$last" 2>/dev/null || echo 1)
		if ((cnt <= after)); then
			cat "$dir/flip/$last"
			exit 0
		fi
	fi
	if [[ -f "$dir/health/$last" ]]; then
		cat "$dir/health/$last"
	else
		cat "$dir/health/default" 2>/dev/null || echo starting
	fi
	;;
image)
	sub="${1:-}"
	shift || true
	case "$sub" in
	inspect)
		if [[ -f "$dir/images-missing" ]]; then
			# An empty file makes every image missing; a populated one names
			# the only refs this host lacks.
			if [[ ! -s "$dir/images-missing" ]] || grep -qxF -- "${1:-}" "$dir/images-missing"; then
				echo "Error response from daemon: No such image" >&2
				exit 1
			fi
		fi
		# local-images, when present, lists the only refs on this host;
		# `docker tag` adds to it.
		if [[ -f "$dir/local-images" ]] && ! grep -qxF -- "${1:-}" "$dir/local-images"; then
			echo "Error response from daemon: No such image" >&2
			exit 1
		fi
		echo "[]"
		;;
	ls)
		if [[ -f "$dir/image-ls-fails" ]]; then
			echo "Error response from daemon: cannot list images" >&2
			exit 1
		fi
		if [[ -f "$dir/images-list" ]]; then
			cat "$dir/images-list"
		else
			printf 'clanka/assistant:%s|2026-01-01 00:00:00 +0000 UTC|0123456789ab\n' "${GIT_SHA:-dev}"
		fi
		;;
	rmi)
		if [[ -f "$dir/rmi-fails" ]] && grep -qxF -- "${1:-}" "$dir/rmi-fails"; then
			echo "Error response from daemon: conflict: image is being used by a container" >&2
			exit 1
		fi
		printf 'Untagged: %s\n' "${1:-}"
		;;
	*) echo "stub image $sub $*" ;;
	esac
	;;
ps)
	if [[ -f "$dir/ps-fails" ]]; then
		echo "Cannot connect to the Docker daemon" >&2
		exit 1
	fi
	# Audio-owner / service probe. Supports project + service label filters,
	# `-q`, and `--format` for either service or project labels.
	svc=""
	proj=""
	ids=0
	fmt=""
	for arg in "$@"; do
		case "$arg" in
		label=com.docker.compose.service=*) svc="${arg##*=}" ;;
		label=com.docker.compose.project=*) proj="${arg##*=}" ;;
		-q) ids=1 ;;
		*com.docker.compose.project*) fmt="project" ;;
		*com.docker.compose.service*) fmt="service" ;;
		esac
	done
	own_proj="${COMPOSE_PROJECT_NAME:-$(basename "$PWD" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9_-]//g')}"
	if [[ -n "$svc" ]]; then
		if [[ -z "$proj" || "$proj" == "$own_proj" ]]; then
			if grep -qxF "$svc" "$dir/running" 2>/dev/null; then
				if [[ "$ids" -eq 1 ]]; then
					echo "cid-$svc"
				elif [[ "$fmt" == "project" ]]; then
					echo "$own_proj"
				else
					echo "$svc"
				fi
			fi
		fi
		if [[ -f "$dir/foreign-running" ]]; then
			while IFS=: read -r fproj fsvc; do
				[[ "$fsvc" == "$svc" ]] || continue
				[[ -z "$proj" || "$proj" == "$fproj" ]] || continue
				if [[ "$ids" -eq 1 ]]; then
					echo "cid-foreign-$fproj-$fsvc"
				elif [[ "$fmt" == "project" ]]; then
					echo "$fproj"
				else
					echo "$fsvc"
				fi
			done <"$dir/foreign-running"
		fi
	else
		cat "$dir/running" 2>/dev/null || true
		if [[ -f "$dir/foreign-running" ]]; then
			while IFS=: read -r fproj fsvc; do
				[[ -n "$fsvc" ]] && echo "$fsvc"
			done <"$dir/foreign-running"
		fi
	fi
	;;
stop)
	for arg in "$@"; do
		case "$arg" in
		cid-*)
			svc="${arg#cid-}"
			grep -vxF "$svc" "$dir/running" >"$dir/running.new" 2>/dev/null || true
			mv "$dir/running.new" "$dir/running"
			echo "stopped $svc" >>"$dir/calls"
			;;
		esac
	done
	echo "stopped"
	;;
start)
	for arg in "$@"; do
		case "$arg" in
		cid-*)
			svc="${arg#cid-}"
			if [[ -f "$dir/removed-containers" ]] && grep -qxF "$svc" "$dir/removed-containers"; then
				echo "Error response from daemon: No such container: $arg" >&2
				exit 1
			fi
			echo "$svc" >>"$dir/running"
			echo "started $svc" >>"$dir/calls"
			;;
		esac
	done
	echo "started"
	;;
tag)
	[[ -f "$dir/local-images" ]] && printf '%s\n' "${2:-}" >>"$dir/local-images"
	echo "tagged"
	;;
pull)
	if [[ -f "$dir/pull-fails" ]]; then
		echo "Error response from daemon: manifest unknown" >&2
		exit 1
	fi
	echo "pulled"
	;;
system)
	if [[ "${1:-}" == "df" ]]; then
		echo "Images 1GB"
	else
		echo "stub system $*"
	fi
	;;
builder)
	echo "stub builder $*"
	;;
*)
	echo "stub docker $cmd $*"
	;;
esac
STUB
	chmod +x "$STUB_BIN/docker"
}

write_docker_stub

new_scenario() {
	SCENARIO="$(mktemp -d "$TMP/scenario.XXXXXX")"
	mkdir -p "$SCENARIO/health"
	set_services assistant
	printf 'clanka/assistant:test\n' >"$SCENARIO/images"
	# The receiver setup must never reach the network in a test. Pre-create
	# its binary and key in the scenario directory.
	mkdir -p "$SCENARIO/soloist"
	printf '#!/bin/sh\nexit 0\n' >"$SCENARIO/soloist/soloist"
	chmod +x "$SCENARIO/soloist/soloist"
	printf 'test-key\n' >"$SCENARIO/soloist/api-key"
	chmod 600 "$SCENARIO/soloist/api-key"
	echo healthy >"$SCENARIO/health/default"
	# The fixture repo's assistant builds from ./assistant (see new_repo).
	printf '{"services":{"assistant":{"build":{"context":"assistant","dockerfile":"Dockerfile"}}}}\n' >"$SCENARIO/config.json"
	: >"$SCENARIO/calls"
	: >"$SCENARIO/env"
}

set_services() {
	printf '%s\n' "$@" >"$SCENARIO/services"
	printf '%s\n' "$@" >"$SCENARIO/containers"
}

set_health() {
	local svc=$1 status=$2 started=${3:-}
	if [[ -n "$started" ]]; then
		echo "$status $started" >"$SCENARIO/health/cid-$svc"
	else
		echo "$status" >"$SCENARIO/health/cid-$svc"
	fi
}

# Return `status startedAt` from `flip/cid-$svc` for the first `after` inspect
# calls (default 1), then fall through to the normal health file. Used to model a
# container that is still warming up on the first poll but healthy on the next.
set_health_flip() {
	local svc=$1 status=$2 started=$3 after=${4:-1}
	mkdir -p "$SCENARIO/flip" "$SCENARIO/flip-after"
	echo "$status $started" >"$SCENARIO/flip/cid-$svc"
	echo "$after" >"$SCENARIO/flip-after/cid-$svc"
}

git_config() {
	git -C "$1" config user.email "deploy-test@example.com"
	git -C "$1" config user.name "deploy test"
}

new_repo() {
	local repo remote
	repo="$(mktemp -d "$TMP/repo.XXXXXX")"
	mkdir -p "$repo/scripts"
	cp "$DEPLOY_SRC" "$repo/scripts/deploy.sh"
	cp "$MAKE_SRC" "$repo/Makefile" 2>/dev/null || true
	cp "$REPO_ROOT/scripts/soloist-setup.sh" "$repo/scripts/soloist-setup.sh"
	cp "$REPO_ROOT/scripts/prune-images.sh" "$repo/scripts/prune-images.sh"
	cp "$REPO_ROOT/scripts/image-keys.py" "$repo/scripts/image-keys.py"
	# A deterministic smoke fixture: real smoke.sh is covered by smoke_test.sh
	# and needs a live core, which this deploy fixture deliberately lacks.
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/usr/bin/env bash
echo "smoke: ok fixture"
EOF
	mkdir -p "$repo/assistant"
	echo 'FROM scratch' >"$repo/assistant/Dockerfile"
	chmod +x "$repo/scripts/deploy.sh" "$repo/scripts/soloist-setup.sh" "$repo/scripts/prune-images.sh" "$repo/scripts/smoke.sh"
	cat >"$repo/docker-compose.yml" <<'YAML'
services:
  assistant:
    image: clanka/assistant:${GIT_SHA:-dev}
YAML
	git -C "$repo" init -q -b main
	git_config "$repo"
	echo one >"$repo/tracked.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "initial"
	remote="$(mktemp -d "$TMP/remote.XXXXXX")"
	git init -q --bare -b main "$remote"
	git -C "$repo" remote add origin "$remote"
	git -C "$repo" push -q -u origin main
	echo "$repo"
}

run_deploy() {
	local repo=$1
	shift
	OUT="$TMP/output.$$"
	(
		cd "$repo" || exit 99
		STUB_DOCKER_DIR="$SCENARIO" PATH="$STUB_BIN:$PATH" \
			DEPLOY_HEALTH_TIMEOUT="${DEPLOY_HEALTH_TIMEOUT:-5}" \
			DEPLOY_POLL_INTERVAL="${DEPLOY_POLL_INTERVAL:-0.1}" \
			DEPLOY_COLD_START_GRACE="${DEPLOY_COLD_START_GRACE:-150}" \
			SOLOIST_DIR="$SCENARIO/soloist" \
			SOLOIST_BINARY="$SCENARIO/soloist/soloist" \
			SOLOIST_LEGACY_DIR="$SCENARIO/legacy" \
			bash scripts/deploy.sh "$@"
	) >"$OUT" 2>&1
	STATUS=$?
}

run_make() {
	local repo=$1 target=$2
	OUT="$TMP/output.$$"
	(
		cd "$repo" || exit 99
		# The outer `make test` exports GIT_SHA for its own repo; the fixture
		# Makefile must derive its own SHA.
		unset GIT_SHA DOCKER_DEFAULT_PLATFORM
		STUB_DOCKER_DIR="$SCENARIO" PATH="$STUB_BIN:$PATH" \
			SOLOIST_DIR="$SCENARIO/soloist" \
			SOLOIST_BINARY="$SCENARIO/soloist/soloist" \
			SOLOIST_LEGACY_DIR="$SCENARIO/legacy" \
			make "$target"
	) >"$OUT" 2>&1
	STATUS=$?
}

assert_status() {
	local want=$1 desc=$2
	if [[ "$STATUS" == "$want" ]]; then pass; else fail "$desc: exit $STATUS, want $want"; fi
}

assert_nonzero() {
	local desc=$1
	if [[ "$STATUS" -ne 0 ]]; then pass; else fail "$desc: expected a non-zero exit, got 0"; fi
}

assert_out_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$OUT"; then pass; else fail "$desc: output lacks '$needle'"; fi
}

assert_out_not_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$OUT"; then fail "$desc: output unexpectedly contains '$needle'"; else pass; fi
}

assert_calls_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$SCENARIO/calls"; then pass; else fail "$desc: docker calls lack '$needle'"; fi
}

assert_calls_not_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$SCENARIO/calls"; then fail "$desc: docker calls unexpectedly contain '$needle'"; else pass; fi
}

assert_env_contains() {
	local desc=$1 needle=$2
	if grep -qxF -- "$needle" "$SCENARIO/env"; then pass; else fail "$desc: docker env lacks '$needle'"; fi
}

assert_calls_order() {
	local desc=$1 first=$2 second=$3 first_line second_line
	first_line="$(grep -nF -- "$first" "$SCENARIO/calls" | head -n 1 | cut -d: -f1 || true)"
	second_line="$(grep -nF -- "$second" "$SCENARIO/calls" | head -n 1 | cut -d: -f1 || true)"
	if [[ -n "$first_line" && -n "$second_line" ]] && ((first_line < second_line)); then
		pass
	else
		fail "$desc: '$first' (line ${first_line:-none}) is not before '$second' (line ${second_line:-none})"
	fi
}

assert_elapsed_under() {
	local desc=$1 limit=$2 start=$3
	local elapsed=$(($(date +%s) - start))
	if ((elapsed < limit)); then pass; else fail "$desc: took ${elapsed}s, want under ${limit}s"; fi
}

test_help() {
	local repo
	repo=$(new_repo)
	new_scenario
	run_deploy "$repo" --help
	assert_status 0 "help exits zero"
	assert_out_contains "help prints usage" "Usage: scripts/deploy.sh"
	assert_calls_not_contains "help does not touch docker" "docker compose up"
}

test_refuses_dirty_worktree() {
	local repo
	repo=$(new_repo)
	new_scenario
	echo dirty >>"$repo/tracked.txt"
	run_deploy "$repo"
	assert_nonzero "dirty worktree is refused"
	assert_out_contains "dirty worktree message" "local changes"
	assert_calls_not_contains "dirty worktree never reaches compose up" "docker compose up"
}

test_deploys_current_branch() {
	local repo sha
	repo=$(new_repo)
	sha=$(git -C "$repo" rev-parse --short HEAD)
	new_scenario
	run_deploy "$repo"
	assert_status 0 "clean deploy succeeds"
	assert_out_contains "deploy reports healthy services" "healthy"
	assert_out_contains "deploy pulls before building" "Already up to date"
	assert_calls_contains "deploy starts the stack from prepared images" "docker compose up -d --no-build --remove-orphans"
	assert_env_contains "images are tagged with the short SHA" "GIT_SHA=$sha"
	if [[ "$(git -C "$repo" rev-parse --abbrev-ref HEAD)" == "main" ]]; then pass; else fail "deploy leaves the tracked branch checked out"; fi
}

test_deploy_refuses_a_running_voice_owner() {
	local repo
	repo=$(new_repo)
	new_scenario
	printf '%s\n' voice >"$SCENARIO/running"
	run_deploy "$repo"
	assert_nonzero "legacy deploy refuses a running voice owner"
	assert_out_contains "deploy explains how to switch owners" "stop the running audio owner"
	assert_calls_not_contains "owner conflict prevents Compose up" "docker compose up"
}

test_make_up_refuses_a_running_voice_owner() {
	local repo
	repo=$(new_repo)
	new_scenario
	printf '%s\n' voice >"$SCENARIO/running"
	run_make "$repo" up
	assert_nonzero "make up refuses while voice runs"
	assert_out_contains "make up explains the audio-owner conflict" "stop the running audio owner"
	assert_calls_not_contains "the refusal prevents compose up" "docker compose up -d"
}

test_deploys_behind_upstream() {
	local repo other remote sha
	repo=$(new_repo)
	remote=$(git -C "$repo" remote get-url origin)
	other="$(mktemp -d "$TMP/other.XXXXXX")"
	git clone -q "$remote" "$other"
	git_config "$other"
	echo remote >"$other/remote.txt"
	git -C "$other" add -A
	git -C "$other" commit -qm remote
	git -C "$other" push -q origin main
	sha=$(git -C "$other" rev-parse --short HEAD)
	new_scenario
	run_deploy "$repo"
	assert_status 0 "behind branch deploys"
	assert_out_contains "deploy fast-forwards the branch" "Fast-forward"
	assert_env_contains "pulled images are tagged with the new SHA" "GIT_SHA=$sha"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$(git -C "$other" rev-parse HEAD)" ]]; then pass; else fail "deploy reaches the new upstream"; fi
}

test_waits_for_every_service() {
	local repo
	repo=$(new_repo)
	new_scenario
	set_services assistant tts
	set_health assistant healthy
	set_health tts healthy
	run_deploy "$repo"
	assert_status 0 "multi-service deploy succeeds"
	assert_out_contains "deploy waits for all services" "all 2 service"
	assert_calls_contains "deploy checks the second service" "docker compose ps -a -q tts"
}

test_provisions_the_receiver_before_compose_up() {
	local repo
	repo=$(new_repo)
	new_scenario
	set_services assistant soloist
	set_health assistant healthy
	set_health soloist healthy
	run_deploy "$repo"
	assert_status 0 "deploy with a receiver succeeds"
	assert_out_contains "deploy prepares the receiver" "using existing receiver binary"
	assert_calls_contains "receiver setup runs before compose up" "docker compose up -d --no-build --remove-orphans"
}

test_deploy_without_spotify_key_skips_receiver() {
	local repo
	repo=$(new_repo)
	new_scenario
	# The checked-in compose defines soloist behind the spotify profile, but
	# with no key the profile is inactive: config --services (like Compose)
	# omits it, and ps --services (after up) cannot list it either.
	set_services assistant soloist
	printf 'soloist\n' >"$SCENARIO/inactive-services"
	printf 'assistant\n' >"$SCENARIO/containers"
	rm -f "$SCENARIO/soloist/api-key"
	run_deploy "$repo"
	assert_status 0 "deploy without a Spotify key succeeds"
	assert_out_not_contains "deploy never provisions the receiver" "using existing receiver binary"
	assert_calls_not_contains "deploy never health-checks the profiled service" "docker compose ps -a -q soloist"
	assert_out_contains "deploy waits only for the running service" "all 1 service"
}

test_deploy_with_spotify_key_enables_profile() {
	local repo
	repo=$(new_repo)
	new_scenario
	# Key present (new_scenario) -> profile active, receiver provisioned, and
	# ps --services includes soloist after up.
	set_services assistant soloist
	set_health assistant healthy
	set_health soloist healthy
	run_deploy "$repo"
	assert_status 0 "deploy with a Spotify key succeeds"
	assert_env_contains "deploy exports the spotify profile" "COMPOSE_PROFILES=spotify"
	assert_out_contains "deploy provisions the receiver" "using existing receiver binary"
	assert_calls_contains "deploy health-checks the receiver" "docker compose ps -a -q soloist"
	assert_out_contains "deploy waits for both services" "all 2 service"
}

test_receiver_preserves_selected_profiles() {
	local repo
	repo=$(new_repo)
	new_scenario
	set_services assistant soloist hermes
	set_health assistant healthy
	set_health soloist healthy
	set_health hermes healthy
	printf 'COMPOSE_PROFILES=hermes\n' >"$SCENARIO/compose-environment"
	run_deploy "$repo"
	assert_status 0 "deploy with Hermes and Spotify succeeds"
	assert_env_contains "deploy preserves Hermes when enabling Spotify" "COMPOSE_PROFILES=hermes,spotify"
}

test_make_up_runs_optional_setup_without_key() {
	local repo
	repo=$(new_repo)
	new_scenario
	rm -f "$SCENARIO/soloist/api-key"
	run_make "$repo" up
	assert_status 0 "make up succeeds with no Spotify key"
	assert_out_contains "make up skips the receiver" "Spotify receiver not configured; skipping"
	assert_calls_not_contains "make up does not force the profile" "docker compose up -d --profile"
}

test_rollback_removes_orphans_from_a_newer_service_set() {
	local repo first short
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	# The host still has the newer three-service set; the rollback commit
	# defines only assistant. compose ps can still see the old containers.
	set_services assistant
	printf 'assistant\ntts\nembed\n' >"$SCENARIO/containers"
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/images"
	run_deploy "$repo" "$first"
	assert_status 0 "rollback with orphan containers succeeds"
	assert_calls_contains "rollback removes newer services" "docker compose up -d --no-build --remove-orphans"
	assert_out_contains "rollback waits only for its own service set" "all 1 service"
	assert_calls_contains "rollback still checks its service" "docker compose ps -a -q assistant"
}

test_rollback_stops_staged_audio_owners_before_the_legacy_stack() {
	local repo first short
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	# The rollback target's Compose defines the legacy assistant; the newer
	# generation's voice bridge and lights service are still running.
	set_services assistant
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/images"
	printf 'voice\nlights\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_status 0 "rollback with staged audio owners succeeds"
	assert_calls_contains "the staged voice bridge is stopped" "stopped voice"
	assert_calls_contains "the staged lights service is stopped" "stopped lights"
	assert_calls_order "voice stops before the legacy stack starts" "stopped voice" "docker compose up -d"
	assert_calls_order "lights stops before the legacy stack starts" "stopped lights" "docker compose up -d"
	assert_out_not_contains "the rollback never hits the audio-owner conflict" "stop the running audio owner"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$first" ]]; then pass; else fail "rollback stays on the requested commit"; fi
	if [[ "$(cat "$repo/.git/deployed-sha" 2>/dev/null)" == "$first" ]]; then pass; else fail "rollback records its full SHA after the handoff"; fi
}

test_rollback_validates_the_spotify_image_before_stopping() {
	local repo first before short
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	# The receiver key (created by new_scenario) enables the spotify profile;
	# the receiver is only part of the rollback service set once
	# enable_receiver has run. Its image is the one missing from this host.
	set_services assistant soloist
	printf 'clanka/assistant:%s\nclanka/soloist:%s\n' "$short" "$short" >"$SCENARIO/images"
	printf 'clanka/soloist:%s\n' "$short" >"$SCENARIO/spotify-images"
	printf 'clanka/soloist:%s\n' "$short" >"$SCENARIO/images-missing"
	set_health assistant healthy
	set_health soloist healthy
	printf 'voice\nlights\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_nonzero "a missing spotify rollback image fails the rollback"
	assert_out_contains "the missing spotify image is named" "missing image clanka/soloist:$short"
	assert_calls_not_contains "the staged voice bridge is not stopped before validation" "stopped voice"
	assert_calls_not_contains "the staged lights service is not stopped before validation" "stopped lights"
	assert_calls_not_contains "the rollback never reaches compose up" "docker compose up"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "aborted rollback must restore the original commit"; fi
	if [[ "$(git -C "$repo" rev-parse --abbrev-ref HEAD)" == "main" ]]; then pass; else fail "aborted rollback must restore the original branch"; fi
}

test_rollback_receiver_setup_failure_stops_before_the_audio_handoff() {
	local repo first before
	repo=$(new_repo)
	cat >"$repo/scripts/soloist-setup.sh" <<'EOF'
#!/bin/sh
echo "synthetic receiver setup failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/soloist-setup.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "failing receiver setup"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	new_scenario
	set_services assistant soloist
	printf 'clanka/assistant:%s\nclanka/soloist:%s\n' \
		"$(git -C "$repo" rev-parse --short "$first")" "$(git -C "$repo" rev-parse --short "$first")" >"$SCENARIO/images"
	printf 'voice\nlights\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_nonzero "a receiver setup failure aborts the rollback"
	assert_out_contains "the receiver failure is reported" "could not prepare the Soloist receiver"
	assert_calls_not_contains "no audio owner is stopped before receiver setup" "stopped voice"
	assert_calls_not_contains "the rollback never reaches compose up" "docker compose up"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "receiver failure must restore the original commit"; fi
}

test_rollback_restarts_stopped_audio_owners_when_up_fails() {
	local repo first before short
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/images"
	printf 'voice\nlights\n' >"$SCENARIO/running"
	: >"$SCENARIO/up-fails"
	run_deploy "$repo" "$first"
	assert_nonzero "a failed rollback transition exits non-zero"
	assert_calls_contains "the staged voice bridge was stopped" "stopped voice"
	assert_calls_contains "the stopped voice bridge is started again" "started voice"
	assert_calls_contains "the stopped lights service is started again" "started lights"
	assert_calls_order "the restart follows the stop" "stopped voice" "started voice"
	assert_out_contains "the restart is reported" "restarted cid-voice after the aborted rollback"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "failed up must restore the original commit"; fi
}

test_rollback_does_not_restart_audio_owners_beside_a_running_assistant() {
	local repo first before short
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/images"
	# The legacy assistant is already running and is the surviving audio
	# owner: restarting voice/lights would make two owners fight over Pulse.
	printf 'assistant\nvoice\nlights\n' >"$SCENARIO/running"
	: >"$SCENARIO/up-fails"
	run_deploy "$repo" "$first"
	assert_nonzero "a failed rollback transition exits non-zero"
	assert_calls_contains "the staged voice bridge was stopped" "stopped voice"
	assert_calls_not_contains "a running assistant keeps voice stopped" "started voice"
	assert_calls_not_contains "a running assistant keeps lights stopped" "started lights"
	assert_out_contains "the guard is explained" "not restarting the audio owners"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "failed up must restore the original commit"; fi
}

test_rollback_preserves_staged_containers_and_stops_new_assistant_on_partial_up() {
	local repo first before short
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/images"
	printf 'voice\nlights\n' >"$SCENARIO/running"
	# Model real Docker: --remove-orphans deletes stopped staged containers,
	# and a partial `up` starts assistant before failing.
	: >"$SCENARIO/remove-orphans-deletes-staged"
	: >"$SCENARIO/up-starts-assistant"
	: >"$SCENARIO/up-fails"
	run_deploy "$repo" "$first"
	assert_nonzero "a partially applied rollback exits non-zero"
	if grep -qxF "docker compose up -d --no-build --remove-orphans" "$SCENARIO/calls"; then
		fail "rollback does not prune orphans before health and smoke"
	else
		pass
	fi
	assert_calls_contains "the newly started assistant is stopped on abort" "stopped assistant"
	assert_calls_contains "the preserved voice bridge restarts" "started voice"
	assert_calls_contains "the preserved lights service restarts" "started lights"
	assert_calls_order "newly started assistant stops before voice restarts" "stopped assistant" "started voice"
	assert_out_not_contains "no restart failure warning" "could not restart"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "partial rollback failure must restore the original commit"; fi
}

test_rollback_recovers_staged_audio_when_smoke_fails() {
	local repo first before short
	repo=$(new_repo)
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "synthetic smoke failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "failing smoke"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/images"
	printf 'voice\nlights\n' >"$SCENARIO/running"
	: >"$SCENARIO/remove-orphans-deletes-staged"
	: >"$SCENARIO/up-starts-assistant"
	run_deploy "$repo" "$first"
	assert_nonzero "a rollback whose smoke fails exits non-zero"
	if grep -qxF "docker compose up -d --no-build --remove-orphans" "$SCENARIO/calls"; then
		fail "failed smoke does not prune orphans"
	else
		pass
	fi
	assert_calls_contains "the newly started assistant is stopped after smoke failure" "stopped assistant"
	assert_calls_contains "the preserved voice bridge restarts after smoke failure" "started voice"
	assert_calls_contains "the preserved lights service restarts after smoke failure" "started lights"
	assert_calls_order "assistant stops before voice restarts" "stopped assistant" "started voice"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "failed smoke must restore the original commit"; fi
}

test_rollback_restores_staged_dependencies_before_restarting_voice() {
	local repo first before short
	repo=$(new_repo)
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "synthetic smoke failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "failing smoke"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant wakeword stt tts core web-search
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\nclanka/stt:%s\nclanka/tts:%s\nclanka/core:%s\nclanka/web-search:%s\n' \
		"$short" "$short" "$short" "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nlights\nwakeword\nstt\ntts\ncore\nweb-search\n' >"$SCENARIO/running"
	: >"$SCENARIO/remove-orphans-deletes-staged"
	: >"$SCENARIO/up-starts-assistant"
	# Even with COMPOSE_REMOVE_ORPHANS=1 set, provisional up must pass
	# --remove-orphans=false so staged containers survive through smoke.
	COMPOSE_REMOVE_ORPHANS=1 run_deploy "$repo" "$first"
	assert_nonzero "failed rollback smoke exits non-zero"
	assert_calls_contains "provisional rollback up explicitly disables orphan removal" \
		"docker compose up -d --no-build --remove-orphans=false"
	assert_calls_contains "abort restores original dependency services with --no-deps" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps wakeword stt tts core web-search"
	assert_calls_order "newly started assistant stops before dependency restore" \
		"stopped assistant" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps wakeword stt tts core web-search"
	assert_calls_order "dependency services restore before voice restarts" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps wakeword stt tts core web-search" \
		"started voice"
	assert_calls_contains "voice restarts after dependencies recover" "started voice"
	assert_calls_contains "lights restarts after dependencies recover" "started lights"
	assert_out_not_contains "COMPOSE_REMOVE_ORPHANS=1 did not delete staged containers" "could not restart"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "aborted rollback must restore the original commit"; fi
}

test_rollback_does_not_restart_voice_if_dependency_recovery_fails() {
	local repo first before short
	repo=$(new_repo)
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "synthetic smoke failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "failing smoke"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant wakeword stt tts web-search
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\nclanka/stt:%s\nclanka/tts:%s\nclanka/web-search:%s\n' \
		"$short" "$short" "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nlights\nwakeword\nstt\ntts\nweb-search\n' >"$SCENARIO/running"
	: >"$SCENARIO/up-starts-assistant"
	: >"$SCENARIO/recovery-up-fails"
	run_deploy "$repo" "$first"
	assert_nonzero "failed rollback smoke exits non-zero"
	assert_calls_contains "assistant is still stopped on abort" "stopped assistant"
	assert_calls_not_contains "voice is not restarted onto disconnected dependencies" "started voice"
	assert_out_contains "dependency recovery failure is reported" "staged dependencies did not recover"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "aborted rollback still restores the original commit"; fi
}

test_rollback_fails_closed_before_stopping_when_assistant_preflight_fails() {
	local repo first before short
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/images"
	printf 'voice\nlights\n' >"$SCENARIO/running"
	: >"$SCENARIO/ps-fails"
	run_deploy "$repo" "$first"
	assert_nonzero "an indeterminate assistant preflight aborts the rollback"
	assert_out_contains "the preflight failure is named" "cannot inspect running"
	assert_calls_not_contains "no staged owner is stopped when preflight fails" "stopped voice"
	assert_calls_not_contains "rollback never reaches compose up when preflight fails" "docker compose up"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "preflight failure must restore the original commit"; fi
}

test_rollback_restores_dependencies_even_when_no_staged_owner_was_stopped() {
	local repo first before short
	repo=$(new_repo)
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "synthetic smoke failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "failing smoke"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant wakeword stt tts core web-search
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\nclanka/stt:%s\nclanka/tts:%s\nclanka/core:%s\nclanka/web-search:%s\n' \
		"$short" "$short" "$short" "$short" "$short" "$short" >"$SCENARIO/images"
	# No staged voice/lights running beforehand, but dependencies are running
	# and rollback `up` starts assistant and recreates dependencies before smoke fails.
	printf 'wakeword\nstt\ntts\ncore\nweb-search\n' >"$SCENARIO/running"
	: >"$SCENARIO/up-starts-assistant"
	run_deploy "$repo" "$first"
	assert_nonzero "failed rollback smoke exits non-zero"
	assert_calls_contains "newly started assistant stops even when no staged owner was stopped" "stopped assistant"
	assert_calls_contains "recreated dependencies restore even when no staged owner was stopped" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps wakeword stt tts core web-search"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "aborted rollback must restore the original commit"; fi
}

test_rollback_abort_reuses_captured_dev_tags_with_pull_never() {
	local repo first before short
	repo=$(new_repo)
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "synthetic smoke failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "failing smoke"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant wakeword stt tts core web-search
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\nclanka/stt:%s\nclanka/tts:%s\nclanka/core:%s\nclanka/web-search:%s\n' \
		"$short" "$short" "$short" "$short" "$short" "$short" >"$SCENARIO/images"
	# Staged services are running :dev images (from voice-staging.sh); no
	# :<orig_sha> images exist locally. web-search is originally stopped and
	# must NOT be started during recovery.
	printf 'wakeword\nstt\ntts\ncore\nvoice\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-images"
	printf 'clanka/wakeword:dev\n' >"$SCENARIO/container-images/cid-wakeword"
	printf 'clanka/stt:dev\n' >"$SCENARIO/container-images/cid-stt"
	printf 'clanka/tts:dev\n' >"$SCENARIO/container-images/cid-tts"
	printf 'clanka/core:dev\n' >"$SCENARIO/container-images/cid-core"
	printf 'clanka/voice:dev\n' >"$SCENARIO/container-images/cid-voice"
	: >"$SCENARIO/up-starts-assistant"
	run_deploy "$repo" "$first"
	assert_nonzero "failed smoke aborts rollback"
	grep -qF 'CLANKA_TAG_WAKEWORD=dev' "$SCENARIO/recovery-up-env" && pass || fail "recovery must reuse captured wakeword :dev tag"
	grep -qF 'CLANKA_TAG_CORE=dev' "$SCENARIO/recovery-up-env" && pass || fail "recovery must reuse captured core :dev tag"
	assert_calls_contains "recovery uses --pull never for running deps only" "docker compose up -d --no-build --pull never --remove-orphans=false --no-deps wakeword stt tts core"
	assert_calls_contains "voice restarts after :dev dependencies recover" "started voice"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "aborted rollback must restore original commit"; fi
}

test_rollback_fails_closed_when_original_service_inventory_fails() {
	local repo first before short
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/images"
	printf 'voice\n' >"$SCENARIO/running"
	: >"$SCENARIO/config-services-fails"
	run_deploy "$repo" "$first"
	assert_nonzero "a failed original service inventory aborts rollback"
	assert_out_contains "inventory error is reported" "cannot resolve current services before rollback"
	assert_calls_not_contains "no audio owner is stopped when inventory fails" "stopped voice"
	assert_calls_not_contains "rollback never reaches compose up when inventory fails" "docker compose up"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "failed inventory must leave HEAD unchanged"; fi
}

test_rollback_between_two_voice_revisions_reconciles_voice_image_on_abort() {
	local repo first before short
	repo=$(new_repo)
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "synthetic smoke failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "failing smoke"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	# Both revisions select voice and lights (with docker-compose.voice.yml
	# present on both commits and COMPOSE_PROFILES=lights set), so
	# stop_staged_audio_owners does not stop them; provisional up replaces both
	# with target images and abort must reconcile both + profiles + immutable IDs.
	touch "$repo/docker-compose.voice.yml"
	git -C "$repo" add docker-compose.voice.yml
	git -C "$repo" commit -qm "add voice overlay to first"
	first=$(git -C "$repo" rev-parse HEAD)
	echo three >"$repo/third.txt"
	git -C "$repo" add third.txt
	git -C "$repo" commit -qm "second voice commit"
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	set_services voice lights wakeword stt tts core web-search
	printf 'clanka/voice:%s\nclanka/lights:%s\nclanka/wakeword:%s\nclanka/stt:%s\nclanka/tts:%s\nclanka/core:%s\nclanka/web-search:%s\n' \
		"$short" "$short" "$short" "$short" "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nlights\nwakeword\nstt\ntts\ncore\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-images" "$SCENARIO/container-image-ids"
	printf 'clanka/voice:dev\n' >"$SCENARIO/container-images/cid-voice"
	printf 'clanka/lights:dev\n' >"$SCENARIO/container-images/cid-lights"
	printf 'clanka/wakeword:dev\n' >"$SCENARIO/container-images/cid-wakeword"
	printf 'clanka/stt:dev\n' >"$SCENARIO/container-images/cid-stt"
	printf 'clanka/tts:dev\n' >"$SCENARIO/container-images/cid-tts"
	printf 'clanka/core:dev\n' >"$SCENARIO/container-images/cid-core"
	printf 'sha256:1111111111111111111111111111111111111111111111111111111111111111\n' >"$SCENARIO/container-image-ids/cid-voice"
	printf 'sha256:2222222222222222222222222222222222222222222222222222222222222222\n' >"$SCENARIO/container-image-ids/cid-lights"
	printf 'sha256:3333333333333333333333333333333333333333333333333333333333333333\n' >"$SCENARIO/container-image-ids/cid-wakeword"
	COMPOSE_PROFILES=lights run_deploy "$repo" "$first"
	assert_nonzero "failed voice-to-voice rollback aborts"
	assert_calls_contains "dependencies restore before reconciling voice and lights" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps wakeword stt tts core"
	assert_calls_contains "rejected voice and lights images reconcile back together" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps voice lights"
	assert_calls_order "dependencies restore before voice and lights reconcile" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps wakeword stt tts core" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps voice lights"
	grep -qF 'COMPOSE_PROFILES=lights' "$SCENARIO/recovery-up-env" && pass || fail "abort recovery must restore COMPOSE_PROFILES=lights"
	grep -qF 'docker-compose.voice.yml' "$SCENARIO/recovery-up-env" && pass || fail "abort recovery must preserve docker-compose.voice.yml overlay"
	grep -qF 'sha256:1111111111111111111111111111111111111111111111111111111111111111' "$SCENARIO/recovery-override-snapshot" && pass || fail "voice recovery must pin immutable .Image ID"
	grep -qF 'sha256:2222222222222222222222222222222222222222222222222222222222222222' "$SCENARIO/recovery-override-snapshot" && pass || fail "lights recovery must pin immutable .Image ID"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "aborted voice-to-voice rollback must restore original commit"; fi
}

test_rollback_refuses_foreign_project_audio_owner_without_stopping_it() {
	local repo first before short
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant wakeword
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\n' "$short" "$short" >"$SCENARIO/images"
	printf 'voice\n' >"$SCENARIO/running"
	printf 'otherproj:voice\notherproj:wakeword\n' >"$SCENARIO/foreign-running"
	run_deploy "$repo" "$first"
	assert_nonzero "rollback refuses when another Compose project owns voice"
	assert_out_contains "foreign project refusal names the other project" "another Compose project (otherproj) owns voice"
	assert_calls_not_contains "rollback never stops a foreign project's voice container" "cid-foreign-otherproj-voice"
	assert_calls_not_contains "rollback refuses before stopping even local voice" "stopped voice"
	assert_calls_not_contains "rollback never inspects foreign wakeword image" "cid-foreign-otherproj-wakeword"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "foreign-owner refusal must restore HEAD"; fi
}

test_rollback_fails_before_checkout_when_running_image_id_cannot_be_captured() {
	local repo first before short
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant wakeword
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\n' "$short" "$short" >"$SCENARIO/images"
	printf 'wakeword\nvoice\n' >"$SCENARIO/running"
	: >"$SCENARIO/image-id-inspect-fails"
	run_deploy "$repo" "$first"
	assert_nonzero "rollback fails closed when running image ID cannot be inspected"
	assert_out_contains "image ID inspect failure is explained" "cannot inspect running image ID"
	assert_calls_not_contains "no audio owner is stopped when image ID capture fails" "stopped voice"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "image ID capture failure must leave HEAD untouched"; fi
}

test_voice_rollback_refuses_foreign_voice_owner() {
	local repo first before short
	repo=$(new_repo)
	touch "$repo/docker-compose.voice.yml"
	git -C "$repo" add docker-compose.voice.yml
	git -C "$repo" commit -qm "voice commit 1"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add second.txt
	git -C "$repo" commit -qm "voice commit 2"
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services voice wakeword stt tts core web-search
	printf 'clanka/voice:%s\nclanka/wakeword:%s\nclanka/stt:%s\nclanka/tts:%s\nclanka/core:%s\nclanka/web-search:%s\n' \
		"$short" "$short" "$short" "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\n' >"$SCENARIO/running"
	printf 'otherproj:voice\n' >"$SCENARIO/foreign-running"
	run_deploy "$repo" "$first"
	assert_nonzero "voice-to-voice rollback refuses a foreign voice owner"
	assert_out_contains "foreign voice refusal names the other project" "another Compose project (otherproj) owns voice"
	assert_calls_not_contains "voice rollback never reaches compose up beside a foreign voice owner" "docker compose up"
	assert_calls_not_contains "voice rollback never stops foreign voice" "cid-foreign-otherproj-voice"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "foreign voice refusal must restore HEAD"; fi
}

test_rollback_abort_fails_closed_when_recovery_override_cannot_be_created() {
	local repo first before short
	repo=$(new_repo)
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "synthetic smoke failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "failing smoke"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant wakeword
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\n' "$short" "$short" >"$SCENARIO/images"
	printf 'wakeword\nvoice\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-images" "$SCENARIO/container-image-ids"
	printf 'clanka/wakeword:dev\n' >"$SCENARIO/container-images/cid-wakeword"
	printf 'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n' >"$SCENARIO/container-image-ids/cid-wakeword"
	: >"$SCENARIO/up-starts-assistant"
	# Point TMPDIR at a nonexistent path so mktemp fails during override creation.
	TMPDIR="$SCENARIO/no-such-tmpdir" run_deploy "$repo" "$first"
	assert_nonzero "failed smoke aborts rollback"
	assert_out_contains "override creation failure is reported" "could not create rollback recovery override file"
	assert_out_contains "unpinned fallback is refused" "refusing to restore dependency services"
	assert_calls_not_contains "recovery must NOT invoke compose up with unpinned tags when override fails" "--no-deps wakeword"
	assert_calls_not_contains "voice is not restarted when pinned dependency recovery failed" "started voice"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "aborted rollback must still restore HEAD"; fi

	# Also verify a non-sha256 unusable running image ID fails closed before checkout.
	new_scenario
	set_services assistant wakeword
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\n' "$short" "$short" >"$SCENARIO/images"
	printf 'wakeword\nvoice\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-image-ids"
	printf 'not-a-sha256\n' >"$SCENARIO/container-image-ids/cid-wakeword"
	run_deploy "$repo" "$first"
	assert_nonzero "unusable non-sha256 image ID fails closed before checkout"
	assert_out_contains "unusable image ID error is explained" "unusable running image ID"
	assert_calls_not_contains "unusable image ID aborts before stopping voice" "stopped voice"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "unusable image ID must leave HEAD unchanged"; fi
}

test_legacy_to_legacy_rollback_abort_reconciles_original_assistant() {
	local repo first before short
	repo=$(new_repo)
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "synthetic smoke failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "failing smoke"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant wakeword
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\n' "$short" "$short" >"$SCENARIO/images"
	# Preexisting legacy assistant is running before rollback starts.
	printf 'assistant\nwakeword\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-image-ids"
	printf 'sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n' >"$SCENARIO/container-image-ids/cid-assistant"
	printf 'sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc\n' >"$SCENARIO/container-image-ids/cid-wakeword"
	run_deploy "$repo" "$first"
	assert_nonzero "failed legacy-to-legacy rollback smoke aborts"
	assert_calls_contains "aborted legacy-to-legacy rollback reconciles original assistant" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps assistant"
	assert_calls_order "dependencies restore before original assistant reconciles" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps wakeword" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps assistant"
	grep -qF 'sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb' "$SCENARIO/recovery-override-snapshot" &&
		pass || fail "assistant reconciliation must pin its original immutable .Image ID"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "aborted legacy-to-legacy rollback must restore HEAD"; fi
}

test_rollback_auto_carries_running_lights_profile_into_compatible_target() {
	local repo first before short
	repo=$(new_repo)
	touch "$repo/docker-compose.voice.yml"
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "smoke: ok"
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "voice+lights commit 1"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add second.txt
	git -C "$repo" commit -qm "voice+lights commit 2"
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services voice lights wakeword core
	: >"$SCENARIO/lights-profile-service"
	printf 'clanka/voice:%s\nclanka/lights:%s\nclanka/wakeword:%s\nclanka/core:%s\n' \
		"$short" "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nlights\nwakeword\ncore\n' >"$SCENARIO/running"
	# Bare rollback without COMPOSE_PROFILES set: lights is running, so deploy.sh
	# must auto-carry COMPOSE_PROFILES=lights into the compatible target!
	run_deploy "$repo" "$first"
	assert_status 0 "bare rollback with running lights succeeds on compatible target"
	assert_calls_contains "health check includes auto-carried lights service" "docker compose ps -a -q lights"
	grep -qF 'COMPOSE_PROFILES=lights' "$SCENARIO/env" &&
		pass || fail "bare rollback must carry lights profile into compatible target"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$first" ]]; then pass; else fail "successful rollback stays on target commit"; fi
}

test_rollback_rejects_short_sha256_and_preserves_originally_stopped_deps() {
	local repo first before short
	repo=$(new_repo)
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "synthetic smoke failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "failing smoke"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")

	# 1. A short/malformed sha256: prefix is rejected before checkout.
	new_scenario
	set_services assistant wakeword
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\n' "$short" "$short" >"$SCENARIO/images"
	printf 'wakeword\nvoice\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-image-ids"
	printf 'sha256:short123\n' >"$SCENARIO/container-image-ids/cid-wakeword"
	run_deploy "$repo" "$first"
	assert_nonzero "short sha256 image ID fails closed before checkout"
	assert_out_contains "short sha256 error is reported" "unusable running image ID"
	assert_calls_not_contains "short sha256 aborts before stopping voice" "stopped voice"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "short sha256 must leave HEAD unchanged"; fi

	# 2. Mixed running (wakeword) + originally stopped (stt): provisional up
	# starts stt, smoke fails, abort must pin & restore ONLY wakeword (never
	# passing unpinned stt to recovery up) and stop newly started stt.
	new_scenario
	set_services assistant wakeword stt
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\nclanka/stt:%s\n' "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'wakeword\nvoice\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-image-ids"
	printf 'sha256:1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef\n' >"$SCENARIO/container-image-ids/cid-wakeword"
	printf 'assistant\nstt\n' >"$SCENARIO/up-starts-services"
	run_deploy "$repo" "$first"
	assert_nonzero "failed smoke aborts rollback"
	assert_calls_contains "originally stopped stt started by provisional up is stopped on abort" "stopped stt"
	assert_calls_contains "recovery restores only originally running wakeword" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps wakeword"
	assert_calls_not_contains "recovery never passes originally stopped stt to up" "--no-deps wakeword stt"
	grep -qF 'sha256:1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef' "$SCENARIO/recovery-override-snapshot" &&
		pass || fail "recovery override must pin wakeword full sha256 ID"
	if grep -qF 'stt:' "$SCENARIO/recovery-override-snapshot" 2>/dev/null; then
		fail "recovery override must not contain originally stopped stt"
	else
		pass
	fi
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "aborted rollback must restore HEAD"; fi

	# 3. If a pinned immutable image disappears before recovery, fail closed
	# rather than falling back to a mutable tag.
	new_scenario
	set_services assistant wakeword stt
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\nclanka/stt:%s\n' "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'wakeword\nstt\nvoice\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-image-ids"
	printf 'sha256:1111111111111111111111111111111111111111111111111111111111111111\n' >"$SCENARIO/container-image-ids/cid-wakeword"
	printf 'sha256:2222222222222222222222222222222222222222222222222222222222222222\n' >"$SCENARIO/container-image-ids/cid-stt"
	printf 'sha256:2222222222222222222222222222222222222222222222222222222222222222\n' >"$SCENARIO/up-removes-image"
	: >"$SCENARIO/up-starts-assistant"
	run_deploy "$repo" "$first"
	assert_nonzero "failed smoke aborts rollback"
	assert_out_contains "missing pin for stt fails closed without partial override" "is not available locally; refusing unpinned rollback recovery"
	assert_calls_not_contains "partial override never calls recovery compose up" "--no-deps wakeword stt"
	assert_calls_not_contains "voice does not restart when pinned dependency recovery refused" "started voice"

	# 4. Same-generation rollback where optional `lights` dependency of `core`
	# was originally stopped: provisional up starts `lights`, smoke fails, and
	# abort must stop newly started `lights` and never pass it to recovery up.
	touch "$repo/docker-compose.voice.yml"
	git -C "$repo" add docker-compose.voice.yml
	git -C "$repo" commit -qm "add voice overlay for stopped-lights abort"
	local vfirst
	vfirst=$(git -C "$repo" rev-parse HEAD)
	echo three >"$repo/third.txt"
	git -C "$repo" add third.txt
	git -C "$repo" commit -qm "second voice commit for stopped-lights abort"
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$vfirst")
	new_scenario
	set_services voice lights wakeword core
	: >"$SCENARIO/lights-profile-service"
	printf 'clanka/voice:%s\nclanka/lights:%s\nclanka/wakeword:%s\nclanka/core:%s\n' \
		"$short" "$short" "$short" "$short" >"$SCENARIO/images"
	# voice, wakeword, core are running; lights is originally STOPPED.
	printf 'voice\nwakeword\ncore\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-image-ids"
	printf 'sha256:1111111111111111111111111111111111111111111111111111111111111111\n' >"$SCENARIO/container-image-ids/cid-voice"
	printf 'sha256:2222222222222222222222222222222222222222222222222222222222222222\n' >"$SCENARIO/container-image-ids/cid-wakeword"
	printf 'sha256:3333333333333333333333333333333333333333333333333333333333333333\n' >"$SCENARIO/container-image-ids/cid-core"
	printf 'lights\n' >"$SCENARIO/up-starts-services"
	COMPOSE_PROFILES=lights run_deploy "$repo" "$vfirst"
	assert_nonzero "same-generation rollback with failing smoke aborts"
	assert_calls_contains "originally stopped lights started by provisional up is stopped on abort" "stopped lights"
	assert_calls_contains "abort reconciles only originally running voice" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps voice"
	assert_calls_not_contains "abort never reconciles originally stopped lights" "--no-deps voice lights"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "aborted same-generation rollback must restore HEAD"; fi

	# 5. Full service inventory covers dashboard-web and soloist too: when both
	# are running before rollback, abort pins & restores both; when soloist is
	# originally stopped and started by provisional up, abort stops soloist.
	git -C "$repo" checkout -q main
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant dashboard-web soloist embed
	printf 'clanka/assistant:%s\nclanka/dashboard-web:%s\nclanka/soloist:%s\nclanka/embed:%s\n' \
		"$short" "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'assistant\ndashboard-web\nsoloist\nembed\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-image-ids"
	printf 'sha256:1111111111111111111111111111111111111111111111111111111111111111\n' >"$SCENARIO/container-image-ids/cid-assistant"
	printf 'sha256:4444444444444444444444444444444444444444444444444444444444444444\n' >"$SCENARIO/container-image-ids/cid-dashboard-web"
	printf 'sha256:5555555555555555555555555555555555555555555555555555555555555555\n' >"$SCENARIO/container-image-ids/cid-soloist"
	printf 'sha256:6666666666666666666666666666666666666666666666666666666666666666\n' >"$SCENARIO/container-image-ids/cid-embed"
	run_deploy "$repo" "$first"
	assert_nonzero "failed legacy rollback with dashboard-web and soloist aborts"
	assert_calls_contains "abort restores dashboard-web, soloist, and embed before assistant" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps dashboard-web soloist embed"
	grep -qF 'sha256:4444444444444444444444444444444444444444444444444444444444444444' "$SCENARIO/recovery-override-snapshot" &&
		pass || fail "dashboard-web recovery must pin its immutable .Image ID"
	grep -qF 'sha256:5555555555555555555555555555555555555555555555555555555555555555' "$SCENARIO/recovery-override-snapshot" &&
		pass || fail "soloist recovery must pin its immutable .Image ID"

	# Originally stopped soloist started by provisional up is stopped on abort.
	new_scenario
	set_services assistant dashboard-web soloist
	printf 'clanka/assistant:%s\nclanka/dashboard-web:%s\nclanka/soloist:%s\n' \
		"$short" "$short" "$short" >"$SCENARIO/images"
	printf 'assistant\ndashboard-web\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-image-ids"
	printf 'sha256:1111111111111111111111111111111111111111111111111111111111111111\n' >"$SCENARIO/container-image-ids/cid-assistant"
	printf 'sha256:4444444444444444444444444444444444444444444444444444444444444444\n' >"$SCENARIO/container-image-ids/cid-dashboard-web"
	printf 'soloist\n' >"$SCENARIO/up-starts-services"
	run_deploy "$repo" "$first"
	assert_nonzero "failed rollback with originally stopped soloist aborts"
	assert_calls_contains "originally stopped soloist started by provisional up is stopped on abort" "stopped soloist"
	assert_calls_contains "abort restores only originally running dashboard-web" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps dashboard-web"
	assert_calls_not_contains "abort never passes originally stopped soloist to recovery up" "--no-deps dashboard-web soloist"

	# 6. Running target-only service absent from the source Compose config must
	# be refused BEFORE stopping any audio owner or running provisional up.
	git -C "$repo" checkout -q main
	local before_short
	before_short=$(git -C "$repo" rev-parse --short HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant dashboard-web wakeword
	# Source commit lacks dashboard-web; target commit defines dashboard-web.
	printf 'voice\nwakeword\n' >"$SCENARIO/services-at-$before_short"
	printf 'assistant\ndashboard-web\nwakeword\n' >"$SCENARIO/services-at-$short"
	printf 'clanka/assistant:%s\nclanka/dashboard-web:%s\nclanka/wakeword:%s\n' \
		"$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nwakeword\ndashboard-web\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_nonzero "running target-only service absent from source config refuses rollback"
	assert_out_contains "target-only running service refusal is explained" "target-only service dashboard-web is already running"
	assert_calls_not_contains "target-only refusal happens before stopping voice" "stopped voice"
	assert_calls_not_contains "target-only refusal happens before compose up" "docker compose up"
	if [[ "$(git -C "$repo" rev-parse --short HEAD)" == "$before_short" ]]; then pass; else fail "target-only refusal must restore HEAD"; fi

	# When the target-only service is NOT running beforehand, rollback runs and
	# abort stops it cleanly if provisional up started it.
	new_scenario
	set_services assistant dashboard-web wakeword
	printf 'voice\nwakeword\n' >"$SCENARIO/services-at-$before_short"
	printf 'assistant\ndashboard-web\nwakeword\n' >"$SCENARIO/services-at-$short"
	printf 'clanka/assistant:%s\nclanka/dashboard-web:%s\nclanka/wakeword:%s\n' \
		"$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nwakeword\n' >"$SCENARIO/running"
	printf 'assistant\ndashboard-web\n' >"$SCENARIO/up-starts-services"
	run_deploy "$repo" "$first"
	assert_nonzero "aborted rollback with target-only stopped dashboard-web exits non-zero"
	assert_calls_contains "abort stops target-only dashboard-web started by provisional up" "stopped dashboard-web"
	assert_calls_contains "abort restores originally running wakeword" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps wakeword"
	assert_calls_contains "abort restarts preserved voice" "started voice"

	# 7. Exact-name matching: target-only `tool.adapter` must NOT match source
	# service `tool-adapter` via regex `.` wildcard; when running, refuse before
	# stopping voice or running compose up.
	new_scenario
	set_services assistant tool.adapter wakeword
	printf 'voice\ntool-adapter\nwakeword\n' >"$SCENARIO/services-at-$before_short"
	printf 'assistant\ntool.adapter\nwakeword\n' >"$SCENARIO/services-at-$short"
	printf 'clanka/assistant:%s\nclanka/tool.adapter:%s\nclanka/wakeword:%s\n' \
		"$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nwakeword\ntool.adapter\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_nonzero "running target-only tool.adapter must not match source tool-adapter"
	assert_out_contains "exact-name refusal names tool.adapter" "target-only service tool.adapter is already running"
	assert_calls_not_contains "tool.adapter refusal happens before stopping voice" "stopped voice"
	assert_calls_not_contains "tool.adapter refusal happens before compose up" "docker compose up"

	# 8. Implicit docker-compose.override.yml (with COMPOSE_FILE unset and no
	# voice overlay active) must be preserved in recovery COMPOSE_FILE ahead of
	# the generated image-pin file.
	git -C "$repo" checkout -q main
	cat >"$repo/docker-compose.override.yml" <<'YAML'
services:
  wakeword:
    environment:
      KEEP_OVERRIDE: "yes"
YAML
	git -C "$repo" add docker-compose.override.yml
	git -C "$repo" commit -qm "add implicit compose override"
	before=$(git -C "$repo" rev-parse HEAD)
	new_scenario
	set_services assistant wakeword
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\n' "$short" "$short" >"$SCENARIO/images"
	printf 'assistant\nwakeword\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_nonzero "aborted rollback with implicit override exits non-zero"
	grep -qE "^COMPOSE_FILE=${repo}/docker-compose\.yml:${repo}/docker-compose\.override\.yml:.*clanka-rollback-override" "$SCENARIO/recovery-up-env" &&
		pass || fail "abort recovery must preserve implicit docker-compose.override.yml before image pins"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "implicit override abort must restore HEAD"; fi

	# 9. Canonical override precedence: when BOTH compose.override.yml and
	# compose.override.yaml exist, recovery must pick compose.override.yml
	# (matching Compose 5.x's exact override precedence).
	git -C "$repo" checkout -q main
	printf 'services:\n  wakeword:\n    environment:\n      SRC: yml\n' >"$repo/compose.override.yml"
	printf 'services:\n  wakeword:\n    environment:\n      SRC: yaml\n' >"$repo/compose.override.yaml"
	git -C "$repo" add compose.override.yml compose.override.yaml
	git -C "$repo" commit -qm "add both canonical compose override spellings"
	before=$(git -C "$repo" rev-parse HEAD)
	new_scenario
	set_services assistant wakeword
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\n' "$short" "$short" >"$SCENARIO/images"
	printf 'assistant\nwakeword\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_nonzero "aborted rollback with dual override files exits non-zero"
	grep -qE "^COMPOSE_FILE=${repo}/docker-compose\.yml:${repo}/compose\.override\.yml:.*clanka-rollback-override" "$SCENARIO/recovery-up-env" &&
		pass || fail "abort recovery must select compose.override.yml over compose.override.yaml"

	# 10. Dotted source service (`tool.adapter`) with untagged image must not
	# fail on invalid Bash identifier `CLANKA_TAG_TOOL.ADAPTER` during source
	# inventory or abort recovery, and must still pin its immutable .Image ID.
	git -C "$repo" checkout -q main
	new_scenario
	set_services assistant tool.adapter
	printf 'clanka/assistant:%s\nmyreg/tool-adapter\n' "$short" >"$SCENARIO/images"
	printf 'assistant\ntool.adapter\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-images" "$SCENARIO/container-image-ids"
	printf 'myreg/tool-adapter\n' >"$SCENARIO/container-images/cid-tool.adapter"
	printf 'sha256:7777777777777777777777777777777777777777777777777777777777777777\n' >"$SCENARIO/container-image-ids/cid-tool.adapter"
	printf 'sha256:8888888888888888888888888888888888888888888888888888888888888888\n' >"$SCENARIO/container-image-ids/cid-assistant"
	run_deploy "$repo" "$first"
	assert_nonzero "aborted rollback with dotted service exits non-zero"
	assert_calls_contains "dotted source service tool.adapter is recovered with --no-deps" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps tool.adapter"
	grep -qF 'sha256:7777777777777777777777777777777777777777777777777777777777777777' "$SCENARIO/recovery-override-snapshot" &&
		pass || fail "dotted source service must be pinned by immutable .Image ID"
	assert_out_not_contains "dotted service does not trigger invalid identifier error" "not a valid identifier"

	# Recovery must append its pin using the separator from the same dotenv file.
	printf '.env\n' >>"$repo/.git/info/exclude"
	printf 'COMPOSE_FILE=docker-compose.yml|docker-compose.voice.yml\nCOMPOSE_PATH_SEPARATOR=|\n' >"$repo/.env"
	new_scenario
	set_services assistant wakeword
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\n' "$short" "$short" >"$SCENARIO/images"
	printf 'assistant\nwakeword\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_nonzero "failed rollback with dotenv Compose files aborts"
	grep -qF 'COMPOSE_FILE=docker-compose.yml:docker-compose.voice.yml:' "$SCENARIO/recovery-up-env" &&
		pass || fail "abort recovery must preserve dotenv-selected Compose files ahead of the image pin"
}

test_recovery_compose_separators() {
	local repo first short separator overlay
	docker compose version >/dev/null 2>&1 || return 0
	repo=$(new_repo)
	mkdir -p "$repo/sub"
	printf '.env\nsub/.env\n' >>"$repo/.git/info/exclude"
	printf 'SOURCE_SETTING=subdirectory\n' >"$repo/sub/.env"
	cat >"$repo/sub/compose.yaml" <<'YAML'
services:
  wakeword:
    image: scratch
    environment:
      SOURCE_SETTING: "${SOURCE_SETTING}"
  assistant:
    image: scratch
YAML
	cat >"$repo/sub/override.yaml" <<'YAML'
services:
  wakeword:
    environment:
      KEEP_OVERLAY: "yes"
YAML
	cp "$repo/sub/override.yaml" "$repo/sub/over|:ride.yaml"
	printf '# Reject the provisional rollback.\nexit 1\n' >"$repo/scripts/smoke.sh"
	git -C "$repo" add sub scripts/smoke.sh
	git -C "$repo" commit -qm "add separator fixtures"
	first=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short HEAD)
	printf 'second\n' >>"$repo/tracked.txt"
	git -C "$repo" commit -qam "add source revision"

	for separator in - ::; do
		overlay=override.yaml
		[[ "$separator" != :: ]] || overlay='over|:ride.yaml'
		printf 'COMPOSE_FILE=sub/compose.yaml%ssub/%s\nCOMPOSE_PATH_SEPARATOR=%s\nSOURCE_SETTING=root\n' \
			"$separator" "$overlay" "$separator" >"$repo/.env"
		new_scenario
		set_services assistant wakeword
		printf 'clanka/assistant:%s\nclanka/wakeword:%s\n' "$short" "$short" >"$SCENARIO/images"
		printf 'assistant\nwakeword\n' >"$SCENARIO/running"
		command -v docker >"$SCENARIO/recovery-real-docker"
		run_deploy "$repo" "$first"
		assert_nonzero "rollback with separator $separator fails smoke"
		assert_out_contains "rollback with separator $separator reaches recovery" "restored original dependency services"
		if [[ -s "$SCENARIO/recovery-config" ]] && python3 -I -c '
import json, sys
service = json.load(sys.stdin)["services"]["wakeword"]
assert service["image"] == "sha256:" + "0" * 64
assert service["environment"] == {"SOURCE_SETTING": "root", "KEEP_OVERLAY": "yes"}
' <"$SCENARIO/recovery-config"; then
			pass
		else
			fail "real Compose must retain source settings and the image pin with separator $separator"
		fi
	done
}

test_legacy_to_legacy_rollback_abort_restores_embed_before_assistant() {
	local repo first before short
	repo=$(new_repo)
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "synthetic smoke failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "failing smoke"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")

	# 1. Legacy abort restores and health-checks pinned embed before assistant.
	new_scenario
	set_services assistant embed wakeword
	printf 'clanka/assistant:%s\nclanka/embed:%s\nclanka/wakeword:%s\n' "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'assistant\nembed\nwakeword\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-image-ids"
	printf 'sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd\n' >"$SCENARIO/container-image-ids/cid-assistant"
	printf 'sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee\n' >"$SCENARIO/container-image-ids/cid-embed"
	printf 'sha256:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff\n' >"$SCENARIO/container-image-ids/cid-wakeword"
	run_deploy "$repo" "$first"
	assert_nonzero "failed legacy rollback aborts"
	assert_calls_contains "embed is restored alongside wakeword with --no-deps" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps embed wakeword"
	assert_calls_order "embed restores before assistant reconciles" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps embed wakeword" \
		"docker compose up -d --no-build --pull never --remove-orphans=false --no-deps assistant"
	grep -qF 'sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee' "$SCENARIO/recovery-override-snapshot" &&
		pass || fail "embed recovery must pin its immutable .Image ID"
	grep -qF 'sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd' "$SCENARIO/recovery-override-snapshot" &&
		pass || fail "assistant recovery must pin its immutable .Image ID"

	# 2. If embed recovery fails health check, assistant must NOT reconcile.
	new_scenario
	set_services assistant embed wakeword
	printf 'clanka/assistant:%s\nclanka/embed:%s\nclanka/wakeword:%s\n' "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'assistant\nembed\nwakeword\n' >"$SCENARIO/running"
	mkdir -p "$SCENARIO/container-image-ids"
	printf 'sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd\n' >"$SCENARIO/container-image-ids/cid-assistant"
	printf 'sha256:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee\n' >"$SCENARIO/container-image-ids/cid-embed"
	printf 'sha256:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff\n' >"$SCENARIO/container-image-ids/cid-wakeword"
	# embed is healthy for the provisional rollback wait (1st inspect), then exited on recovery!
	set_health_flip embed healthy "$(date -u +%Y-%m-%dT%H:%M:%SZ)" 1
	set_health embed exited
	run_deploy "$repo" "$first"
	assert_nonzero "failed legacy rollback aborts"
	assert_out_contains "failed embed health check prevents assistant reconciliation" "dependencies did not recover; not reconciling assistant"
	assert_calls_not_contains "assistant is not reconciled when embed fails recovery" "--no-deps assistant"
}

test_rollback_lights_profile_honors_compose_env_and_strips_lights_for_legacy() {
	local repo first before short
	repo=$(new_repo)
	touch "$repo/docker-compose.voice.yml"
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "smoke: ok"
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "voice+lights commit 1"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add second.txt
	git -C "$repo" commit -qm "voice+lights commit 2"
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")

	# Case A: .env (compose-environment) has COMPOSE_PROFILES=lights,spotify
	# (shell unset) and lights is running. Compatible target must NOT mask
	# spotify by exporting COMPOSE_PROFILES=lights.
	new_scenario
	set_services voice lights soloist wakeword core
	: >"$SCENARIO/lights-profile-service"
	: >"$SCENARIO/spotify-profile-service"
	printf 'COMPOSE_PROFILES=lights,spotify\n' >"$SCENARIO/compose-environment"
	printf 'clanka/voice:%s\nclanka/lights:%s\nclanka/soloist:%s\nclanka/wakeword:%s\nclanka/core:%s\n' \
		"$short" "$short" "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nlights\nwakeword\ncore\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_status 0 "compatible rollback with .env lights,spotify succeeds"
	assert_calls_contains "lights stays active from .env" "docker compose ps -a -q lights"
	assert_calls_contains "spotify (soloist) is not masked by auto-detected lights" "docker compose ps -a -q soloist"

	# Case B: .env has COMPOSE_PROFILES=spotify (shell unset) and lights is
	# running (auto-detected). Compatible target must export spotify,lights so
	# spotify is preserved alongside auto-carried lights.
	git -C "$repo" checkout -q main
	new_scenario
	set_services voice lights soloist wakeword core
	: >"$SCENARIO/lights-profile-service"
	: >"$SCENARIO/spotify-profile-service"
	printf 'COMPOSE_PROFILES=spotify\n' >"$SCENARIO/compose-environment"
	printf 'clanka/voice:%s\nclanka/lights:%s\nclanka/soloist:%s\nclanka/wakeword:%s\nclanka/core:%s\n' \
		"$short" "$short" "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nlights\nwakeword\ncore\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_status 0 "compatible rollback with .env spotify + running lights succeeds"
	assert_env_contains "auto-carried lights preserves .env spotify profile" "COMPOSE_PROFILES=spotify,lights"
	assert_calls_contains "lights is active on compatible target" "docker compose ps -a -q lights"
	assert_calls_contains "soloist stays active on compatible target" "docker compose ps -a -q soloist"

	# Case C: .env has COMPOSE_PROFILES=lights,spotify (shell unset), rolling
	# back to legacy target selecting assistant (which also defines lights
	# behind profile lights). Must explicitly export COMPOSE_PROFILES=spotify
	# so lights is stripped (not re-enabled from .env) and spotify survives.
	git -C "$repo" checkout -q main
	new_scenario
	set_services assistant lights soloist wakeword
	: >"$SCENARIO/lights-profile-service"
	: >"$SCENARIO/spotify-profile-service"
	printf 'COMPOSE_PROFILES=lights,spotify\n' >"$SCENARIO/compose-environment"
	printf 'clanka/assistant:%s\nclanka/soloist:%s\nclanka/wakeword:%s\n' \
		"$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nlights\nwakeword\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_status 0 "legacy rollback with .env lights,spotify strips lights and keeps spotify"
	assert_env_contains "legacy target exports spotify without lights" "COMPOSE_PROFILES=spotify"
	assert_calls_not_contains "lights is not active alongside legacy assistant" "docker compose ps -a -q lights"
	assert_calls_contains "spotify (soloist) remains active on legacy target" "docker compose ps -a -q soloist"

	# Case D: .env has COMPOSE_PROFILES=lights (shell unset), rolling back to
	# legacy target selecting assistant (without soloist key). Must export
	# COMPOSE_PROFILES="" (not unset!) so .env does not re-enable lights.
	git -C "$repo" checkout -q main
	new_scenario
	rm -f "$SCENARIO/soloist/api-key"
	set_services assistant lights wakeword
	: >"$SCENARIO/lights-profile-service"
	printf 'COMPOSE_PROFILES=lights\n' >"$SCENARIO/compose-environment"
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\n' "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nlights\nwakeword\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_status 0 "legacy rollback with .env lights overrides .env with empty profiles"
	assert_calls_not_contains "empty exported COMPOSE_PROFILES prevents .env from re-enabling lights" "docker compose ps -a -q lights"
	assert_calls_contains "legacy assistant starts cleanly" "docker compose ps -a -q assistant"

	# Case E: abort recovery with .env spotify + auto-detected running lights
	# restores COMPOSE_PROFILES=spotify,lights on recovery up.
	git -C "$repo" checkout -q main
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "synthetic smoke failure" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add scripts/smoke.sh
	git -C "$repo" commit -qm "failing smoke for profile abort"
	local fail_target
	fail_target=$(git -C "$repo" rev-parse HEAD)
	echo three >"$repo/third.txt"
	git -C "$repo" add third.txt
	git -C "$repo" commit -qm "post-fail commit"
	short=$(git -C "$repo" rev-parse --short "$fail_target")
	new_scenario
	set_services assistant lights soloist wakeword
	: >"$SCENARIO/lights-profile-service"
	: >"$SCENARIO/spotify-profile-service"
	printf 'COMPOSE_PROFILES=spotify\n' >"$SCENARIO/compose-environment"
	printf 'clanka/assistant:%s\nclanka/soloist:%s\nclanka/wakeword:%s\n' \
		"$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nlights\nwakeword\n' >"$SCENARIO/running"
	: >"$SCENARIO/up-starts-assistant"
	run_deploy "$repo" "$fail_target"
	assert_nonzero "aborted rollback with .env spotify + running lights exits non-zero"
	assert_env_contains "legacy target stripped lights and kept spotify" "COMPOSE_PROFILES=spotify"
	grep -qF 'COMPOSE_PROFILES=spotify,lights' "$SCENARIO/recovery-up-env" &&
		pass || fail "abort recovery must restore COMPOSE_PROFILES=spotify,lights"

	# Case F: spaced Compose profile syntax ("spotify, lights") in both shell
	# env and .env must still match and strip `lights` cleanly on a legacy
	# target that selects assistant (so assistant+lights never collide).
	git -C "$repo" checkout -q main
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant lights soloist wakeword
	: >"$SCENARIO/lights-profile-service"
	: >"$SCENARIO/spotify-profile-service"
	printf 'clanka/assistant:%s\nclanka/soloist:%s\nclanka/wakeword:%s\n' \
		"$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nlights\nwakeword\n' >"$SCENARIO/running"
	COMPOSE_PROFILES="spotify, lights" run_deploy "$repo" "$first"
	assert_status 0 "legacy rollback with spaced shell COMPOSE_PROFILES='spotify, lights' strips lights"
	assert_env_contains "spaced shell profile list normalizes to spotify without lights" "COMPOSE_PROFILES=spotify"
	assert_calls_not_contains "spaced shell profile list does not activate lights beside assistant" "docker compose ps -a -q lights"
	assert_calls_contains "spaced shell profile list preserves spotify (soloist)" "docker compose ps -a -q soloist"

	git -C "$repo" checkout -q main
	new_scenario
	set_services assistant lights soloist wakeword
	: >"$SCENARIO/lights-profile-service"
	: >"$SCENARIO/spotify-profile-service"
	printf 'COMPOSE_PROFILES=spotify, lights\n' >"$SCENARIO/compose-environment"
	printf 'clanka/assistant:%s\nclanka/soloist:%s\nclanka/wakeword:%s\n' \
		"$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\nlights\nwakeword\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_status 0 "legacy rollback with spaced .env COMPOSE_PROFILES='spotify, lights' strips lights"
	assert_env_contains "spaced .env profile list normalizes to spotify without lights" "COMPOSE_PROFILES=spotify"
	assert_calls_not_contains "spaced .env profile list does not activate lights beside assistant" "docker compose ps -a -q lights"
	assert_calls_contains "spaced .env profile list preserves spotify (soloist)" "docker compose ps -a -q soloist"

	# Case G: multiline COMPOSE_PROFILES (both shell env and .env) with lights
	# stopped and no Soloist key configured: rollback must see lights across
	# the newline, strip it so legacy assistant passes the ownership guard, and
	# preserve unrelated profiles. Also verify enable_receiver preserves
	# multiline profiles from compose-environment.
	git -C "$repo" checkout -q main
	new_scenario
	rm -f "$SCENARIO/soloist/api-key"
	set_services assistant lights soloist wakeword
	: >"$SCENARIO/lights-profile-service"
	: >"$SCENARIO/spotify-profile-service"
	printf 'clanka/assistant:%s\nclanka/soloist:%s\nclanka/wakeword:%s\n' \
		"$short" "$short" "$short" >"$SCENARIO/images"
	printf 'wakeword\n' >"$SCENARIO/running"
	COMPOSE_PROFILES=$'spotify,\nlights' run_deploy "$repo" "$first"
	assert_status 0 "legacy rollback with multiline shell COMPOSE_PROFILES strips lights"
	assert_env_contains "multiline shell profile list normalizes to spotify without lights" "COMPOSE_PROFILES=spotify"
	assert_calls_not_contains "multiline shell profile list does not activate lights beside assistant" "docker compose ps -a -q lights"
	assert_calls_contains "multiline shell profile list preserves spotify (soloist)" "docker compose ps -a -q soloist"

	git -C "$repo" checkout -q main
	new_scenario
	rm -f "$SCENARIO/soloist/api-key"
	set_services assistant lights soloist wakeword
	: >"$SCENARIO/lights-profile-service"
	: >"$SCENARIO/spotify-profile-service"
	printf 'COMPOSE_PROFILES=spotify,\nlights\nOTHER_VAR=1\n' >"$SCENARIO/compose-environment"
	printf 'clanka/assistant:%s\nclanka/soloist:%s\nclanka/wakeword:%s\n' \
		"$short" "$short" "$short" >"$SCENARIO/images"
	printf 'wakeword\n' >"$SCENARIO/running"
	run_deploy "$repo" "$first"
	assert_status 0 "legacy rollback with multiline .env COMPOSE_PROFILES strips lights"
	assert_env_contains "multiline .env profile list normalizes to spotify without lights" "COMPOSE_PROFILES=spotify"
	assert_calls_not_contains "multiline .env profile list does not activate lights beside assistant" "docker compose ps -a -q lights"
	assert_calls_contains "multiline .env profile list preserves spotify (soloist)" "docker compose ps -a -q soloist"

	git -C "$repo" checkout -q main
	new_scenario
	set_services assistant soloist wakeword
	: >"$SCENARIO/spotify-profile-service"
	printf 'COMPOSE_PROFILES=hermes,\nalpha\nOTHER_VAR=1\n' >"$SCENARIO/compose-environment"
	printf 'clanka/assistant:%s\nclanka/soloist:%s\nclanka/wakeword:%s\n' \
		"$short" "$short" "$short" >"$SCENARIO/images"
	run_deploy "$repo" "$first"
	assert_status 0 "receiver setup preserves all profiles from multiline .env"
	assert_env_contains "receiver setup keeps later lines when adding spotify" "COMPOSE_PROFILES=hermes,alpha,spotify"

	# Case H: real Docker Compose structured JSON interpolation ignores an
	# unrelated multiline Z_NOTE variable whose body contains a spoofed
	# `COMPOSE_PROFILES=legacy` line while preserving multiline
	# `COMPOSE_PROFILES="spotify,\n lights"`.
	if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
		local probe_dir resolved_profiles
		probe_dir="$(mktemp -d "$TMP/compose-probe.XXXXXX")"
		printf 'COMPOSE_PROFILES="spotify,\n lights"\nZ_NOTE="hello\nCOMPOSE_PROFILES=legacy"\n' >"$probe_dir/.env"
		resolved_profiles="$(
			env -u COMPOSE_PROFILES -u COMPOSE_FILE -u COMPOSE_ENV_FILES \
				docker compose --project-directory "$probe_dir" -f - config --format json 2>/dev/null <<'YAML' | python3 -I -c 'import json, sys; print(json.load(sys.stdin)["services"]["_clanka_env_probe"]["environment"]["COMPOSE_PROFILES"])'
services:
  _clanka_env_probe:
    image: scratch
    environment:
      COMPOSE_PROFILES: "${COMPOSE_PROFILES:-}"
YAML
		)"
		if [[ "$resolved_profiles" == $'spotify,\n lights' ]]; then
			pass
		else
			fail "real Compose structured probe got '$resolved_profiles' instead of multiline spotify+lights"
		fi
		# Also verify real Docker Compose root .env vs sub/.env precedence via
		# deploy.sh's exact 2-step resolve_compose_env_profiles logic:
		# Case 1: exported COMPOSE_FILE=sub/compose.yaml, root .env=spotify,
		# sub/.env=lights -> root .env wins ('spotify').
		# Case 2: root .env sets a two-file COMPOSE_FILE (no
		# COMPOSE_PROFILES), sub/.env=lights -> falls back to sub/.env ('lights').
		# Case 3: root .env explicitly sets empty COMPOSE_PROFILES=,
		# sub/.env=lights -> explicit empty wins ('').
		mkdir -p "$probe_dir/sub"
		printf 'services:\n  a:\n    image: alpine\n' >"$probe_dir/sub/compose.yaml"
		printf 'COMPOSE_PROFILES=lights\n' >"$probe_dir/sub/.env"
		local helper_src prec_case1 prec_case2 prec_case3
		helper_src="$(awk '/^split_compose_files\(\)/,/^array_contains\(\)/' "$REPO_ROOT/scripts/deploy.sh" | sed '$d')"
		printf 'COMPOSE_PROFILES=spotify\n' >"$probe_dir/.env"
		prec_case1="$(
			cd "$probe_dir" && env -u COMPOSE_PROFILES -u COMPOSE_ENV_FILES COMPOSE_FILE="sub/compose.yaml" \
				bash -euo pipefail -c "die(){ echo \"\$*\" >&2; exit 1; }; $helper_src; resolve_compose_env_profiles"
		)"
		if [[ "$prec_case1" == "spotify" ]]; then
			pass
		else
			fail "real Compose root-vs-subdir probe got '$prec_case1' instead of 'spotify'"
		fi
		printf 'services: {}\n' >"$probe_dir/sub/over:ride.yaml"
		printf 'COMPOSE_FILE=sub/compose.yaml::sub/over:ride.yaml\nCOMPOSE_PATH_SEPARATOR=::\n' >"$probe_dir/.env"
		prec_case2="$(
			cd "$probe_dir" && env -u COMPOSE_PROFILES -u COMPOSE_FILE -u COMPOSE_ENV_FILES \
				bash -euo pipefail -c "die(){ echo \"\$*\" >&2; exit 1; }; $helper_src; resolve_compose_env_profiles"
		)"
		if [[ "$prec_case2" == "lights" ]]; then
			pass
		else
			fail "real Compose root-env-COMPOSE_FILE probe got '$prec_case2' instead of 'lights'"
		fi
		printf 'COMPOSE_PROFILES=\n' >"$probe_dir/.env"
		prec_case3="$(
			cd "$probe_dir" && env -u COMPOSE_PROFILES -u COMPOSE_ENV_FILES COMPOSE_FILE="sub/compose.yaml" \
				bash -euo pipefail -c "die(){ echo \"\$*\" >&2; exit 1; }; $helper_src; resolve_compose_env_profiles"
		)"
		if [[ "$prec_case3" == "" ]]; then
			pass
		else
			fail "real Compose explicit-empty root .env probe got '$prec_case3' instead of ''"
		fi
		rm -rf "$probe_dir"
	fi

	# Case I: enable_receiver with COMPOSE_FILE in a subdirectory probes with
	# `-f sub/docker-compose.yml -f -` and preserves sub/.env lights profile
	# when root .env has no COMPOSE_PROFILES (and honours root .env first when
	# both root .env and sub/.env define COMPOSE_PROFILES).
	git -C "$repo" checkout -q main
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "smoke: ok"
EOF
	chmod +x "$repo/scripts/smoke.sh"
	mkdir -p "$repo/sub"
	printf 'services:\n  assistant:\n    image: clanka/assistant:${GIT_SHA:-dev}\n' >"$repo/sub/docker-compose.yml"
	printf 'COMPOSE_PROFILES=lights\n' >"$repo/sub/.env"
	printf 'sub/.env\n.env\n' >>"$repo/.gitignore"
	git -C "$repo" add scripts/smoke.sh sub/docker-compose.yml .gitignore
	git -C "$repo" commit -qm "add subdir compose file"
	git -C "$repo" push -q origin main
	new_scenario
	set_services voice lights soloist
	: >"$SCENARIO/lights-profile-service"
	: >"$SCENARIO/spotify-profile-service"
	printf 'clanka/voice:test\nclanka/lights:test\nclanka/soloist:test\n' >"$SCENARIO/images"
	COMPOSE_FILE="sub/docker-compose.yml" run_deploy "$repo"
	assert_status 0 "deploy with subdir COMPOSE_FILE succeeds"
	grep -qxF -- "sub/docker-compose.yml" "$SCENARIO/probe-first-files" &&
		pass || fail "resolve_compose_env_profiles must pass effective COMPOSE_FILE ahead of -f -"
	assert_env_contains "enable_receiver preserves subdir .env lights profile alongside spotify" "COMPOSE_PROFILES=lights,spotify"

	# When root .env defines COMPOSE_PROFILES=hermes alongside sub/.env=lights,
	# root .env must win (matching real Compose precedence).
	printf 'COMPOSE_PROFILES=hermes\n' >"$repo/.env"
	new_scenario
	set_services voice lights soloist
	: >"$SCENARIO/lights-profile-service"
	: >"$SCENARIO/spotify-profile-service"
	printf 'clanka/voice:test\nclanka/soloist:test\n' >"$SCENARIO/images"
	COMPOSE_FILE="sub/docker-compose.yml" run_deploy "$repo"
	assert_status 0 "deploy with root .env + sub/.env succeeds"
	assert_env_contains "root .env COMPOSE_PROFILES wins over sub/.env" "COMPOSE_PROFILES=hermes,spotify"
	rm -f "$repo/.env"
	git -C "$repo" checkout -q main
}

test_rollback_refuses_silent_smoke_skip_without_explicit_opt_out() {
	local repo first before short
	repo=$(new_repo)
	# Model the baseline commit's smoke.sh silent skip when Dashboard owner is unset.
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "smoke: warning: ASSISTANT_DASHBOARD_OWNER is empty (Dashboard is off); skipping smoke turn" >&2
exit 0
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "silent skip smoke"
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	set_services assistant wakeword stt tts
	printf 'clanka/assistant:%s\nclanka/wakeword:%s\nclanka/stt:%s\nclanka/tts:%s\n' \
		"$short" "$short" "$short" "$short" >"$SCENARIO/images"
	printf 'voice\n' >"$SCENARIO/running"
	: >"$SCENARIO/up-starts-assistant"
	run_deploy "$repo" "$first"
	assert_nonzero "a silent smoke skip must abort rollback"
	assert_out_contains "silent skip refusal is explained" "skipped without probing"
	if grep -qxF "docker compose up -d --no-build --remove-orphans" "$SCENARIO/calls"; then
		fail "a skipped smoke must not prune staged orphans"
	else
		pass
	fi
	[[ ! -e "$repo/.git/deployed-sha" ]] && pass || fail "a skipped smoke must not advance deployed-sha"
	assert_calls_contains "aborted rollback recovers staged voice" "started voice"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "skipped smoke must restore original commit"; fi

	# Explicit DEPLOY_SMOKE=0 still opts out cleanly.
	new_scenario
	set_services assistant
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/images"
	DEPLOY_SMOKE=0 run_deploy "$repo" "$first"
	assert_status 0 "DEPLOY_SMOKE=0 explicitly opts out of rollback smoke"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$first" ]]; then pass; else fail "explicit opt-out rollback stays on target commit"; fi
}

test_rollback_dependency_list_matches_real_voice_compose_services() {
	local svc real_all_services
	if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
		pass
		return
	fi
	# deploy.sh dynamically inventories every service via Compose --profile '*'
	# rather than maintaining a brittle hardcoded subset.
	if grep -qF "docker compose --profile '*' config --services" "$REPO_ROOT/scripts/deploy.sh"; then
		pass
	else
		fail "deploy.sh must dynamically discover all Compose services via --profile '*' config --services"
	fi
	real_all_services="$(cd "$REPO_ROOT" && docker compose -f docker-compose.yml --profile '*' config --services 2>/dev/null)" || {
		fail "could not resolve real Compose services across all profiles"
		return
	}
	for svc in assistant embed dashboard-web soloist wakeword stt tts core web-search lights voice; do
		if grep -qx "$svc" <<<"$real_all_services"; then
			pass
		else
			fail "real docker-compose.yml --profile '*' config --services is missing expected service '$svc'"
		fi
	done
}

test_reports_timeout_with_diagnostics() {
	local repo start
	repo=$(new_repo)
	new_scenario
	echo starting >"$SCENARIO/health/default"
	start=$(date +%s)
	DEPLOY_HEALTH_TIMEOUT=1 run_deploy "$repo"
	assert_nonzero "unhealthy wait exits non-zero"
	assert_out_contains "timeout is reported" "did not pass"
	assert_out_contains "diagnostics include compose ps" "stub compose ps"
	assert_out_contains "diagnostics include service logs" "stub logs for assistant"
	assert_elapsed_under "health wait is bounded" 8 "$start"
}

test_reports_unhealthy_service() {
	local repo start old
	repo=$(new_repo)
	new_scenario
	# Started two hours ago, so even the cold-start grace has long expired:
	# the deploy must still fail immediately with the existing diagnostics.
	old="$(date -u -d '2 hours ago' +%Y-%m-%dT%H:%M:%SZ)"
	echo "unhealthy $old" >"$SCENARIO/health/default"
	start=$(date +%s)
	DEPLOY_HEALTH_TIMEOUT=30 run_deploy "$repo"
	assert_nonzero "unhealthy service fails the deploy"
	assert_out_contains "failure names the unhealthy state" "unhealthy"
	assert_out_contains "failure dumps the failing service logs" "stub logs for assistant"
	assert_elapsed_under "unhealthy state is not waited out" 8 "$start"
}

test_cold_start_grace_then_healthy() {
	local repo start recent
	repo=$(new_repo)
	new_scenario
	# The assistant started 5s ago and is briefly unhealthy while it warms up
	# (loads settings, probes TTS, warms the voice, starts Tools): that is
	# inside DEPLOY_COLD_START_GRACE, so wait_for_health must keep polling
	# rather than fail. The fixture flips it to healthy on the second poll.
	recent="$(date -u -d '5 seconds ago' +%Y-%m-%dT%H:%M:%SZ)"
	set_health assistant healthy "$recent"
	set_health_flip assistant unhealthy "$recent"
	start=$(date +%s)
	DEPLOY_HEALTH_TIMEOUT=30 run_deploy "$repo"
	assert_status 0 "unhealthy within the cold-start grace then healthy succeeds"
	assert_out_contains "cold-start grace keeps waiting" "still waiting"
	assert_out_contains "deploy reports all services healthy" "all 1 service"
	assert_elapsed_under "deploy completes after the flip" 30 "$start"
}

test_crash_loop_fails_immediately() {
	local repo start recent
	repo=$(new_repo)
	new_scenario
	# A crash-loop reports 'exited'/'dead' regardless of how recently it
	# started; wait_for_health must never treat that as a slow cold start.
	recent="$(date -u -d '2 seconds ago' +%Y-%m-%dT%H:%M:%SZ)"
	echo "exited $recent" >"$SCENARIO/health/cid-assistant"
	start=$(date +%s)
	DEPLOY_HEALTH_TIMEOUT=30 run_deploy "$repo"
	assert_nonzero "a crashed container fails the deploy immediately"
	assert_out_contains "failure names the crash state" "exited"
	assert_elapsed_under "crash-loop is not waited out" 8 "$start"
}

test_health_checks_an_expected_service_that_exited() {
	local repo recent
	repo=$(new_repo)
	new_scenario
	# A voice-staging profile makes `voice` the expected active service (the
	# legacy assistant is behind the inactive legacy profile), but its
	# container exited right after `up`, so `docker compose ps --services`
	# (the old source of truth) omits it. The deploy must still fail and must
	# not advance the ledger.
	set_services assistant voice
	printf 'assistant\n' >"$SCENARIO/inactive-services"
	: >"$SCENARIO/containers"
	printf 'voice\n' >"$SCENARIO/all-containers"
	recent="$(date -u -d '2 seconds ago' +%Y-%m-%dT%H:%M:%SZ)"
	echo "exited $recent" >"$SCENARIO/health/cid-voice"
	DEPLOY_HEALTH_TIMEOUT=30 run_deploy "$repo"
	assert_nonzero "a service that exited after up fails the deploy"
	assert_out_contains "the exited service is named" "voice (exited)"
	assert_calls_contains "the health wait inspects every expected service" "docker compose ps -a -q voice"
	[[ ! -e "$repo/.git/deployed-sha" ]] && pass || fail "a failed health wait must not advance deployed-sha"
}

test_warns_when_pulse_socket_missing() {
	local repo
	repo=$(new_repo)
	new_scenario
	# Point XDG_RUNTIME_DIR at a directory with no Pulse socket so the preflight
	# warns. The deploy must still succeed: a deaf assistant is worse than a
	# failed deploy, and /healthz does not need Pulse.
	XDG_RUNTIME_DIR="$SCENARIO/no-pulse" run_deploy "$repo"
	assert_status 0 "missing Pulse socket only warns, the deploy still succeeds"
	assert_out_contains "preflight warns about the missing Pulse socket" "Pulse native socket not found"
}

test_rollback_reuses_images_without_build() {
	local repo first short
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	short=$(git -C "$repo" rev-parse --short "$first")
	new_scenario
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/images"
	run_deploy "$repo" "$first"
	assert_status 0 "rollback succeeds"
	assert_out_contains "rollback says it reuses images" "reusing"
	assert_calls_contains "rollback brings the stack up without building" "docker compose up -d --no-build --remove-orphans"
	assert_calls_not_contains "rollback never builds" "compose build"
	assert_calls_not_contains "rollback never pulls" "docker pull"
	assert_calls_not_contains "rollback never retags key images" "docker tag "
	assert_env_contains "rollback tags with the rollback SHA" "GIT_SHA=$short"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$first" ]]; then pass; else fail "rollback checks out the requested commit"; fi
	if [[ "$(cat "$repo/.git/deployed-sha")" == "$first" ]]; then pass; else fail "rollback records its full SHA"; fi
}

test_rollback_refuses_missing_image() {
	local repo first before current
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	before=$(git -C "$repo" rev-parse --abbrev-ref HEAD)
	new_scenario
	: >"$SCENARIO/images-missing"
	run_deploy "$repo" "$first"
	assert_nonzero "rollback without an image is refused"
	assert_out_contains "missing image is named" "missing image"
	assert_calls_not_contains "missing image never starts containers" "docker compose up"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$first" ]]; then pass; else fail "missing image leaves HEAD on the original commit"; fi
	current=$(git -C "$repo" rev-parse --abbrev-ref HEAD)
	if [[ "$current" == "$before" ]]; then pass; else fail "missing image leaves the original branch checked out (got '$current')"; fi
}

test_rollback_refuses_unknown_commit() {
	local repo
	repo=$(new_repo)
	new_scenario
	run_deploy "$repo" doesnotexist
	assert_nonzero "unknown commit is refused"
	assert_out_contains "unknown commit is named" "unknown commit"
	assert_calls_not_contains "unknown commit never starts containers" "docker compose up"
}

test_rollback_refuses_dirty_worktree() {
	local repo first before
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	before=$(git -C "$repo" rev-parse HEAD)
	new_scenario
	echo dirty >>"$repo/tracked.txt"
	run_deploy "$repo" "$first"
	assert_nonzero "dirty rollback is refused"
	assert_out_contains "dirty rollback message" "local changes"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$before" ]]; then pass; else fail "dirty rollback leaves HEAD alone"; fi
	assert_calls_not_contains "dirty rollback never starts containers" "docker compose up"
}

test_default_deploy_recovers_from_detached_rollback() {
	local repo first tip
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	tip=$(git -C "$repo" rev-parse HEAD)
	# deploy.sh refuses a branch ahead of its upstream; this case is about
	# returning from detached HEAD, so keep main pushed.
	git -C "$repo" push -q origin main
	new_scenario
	run_deploy "$repo" "$first" || true
	run_deploy "$repo"
	assert_status 0 "deploy after a rollback succeeds"
	if [[ "$(git -C "$repo" rev-parse --abbrev-ref HEAD)" == "main" ]]; then pass; else fail "deploy returns from detached HEAD to the branch"; fi
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$tip" ]]; then pass; else fail "deploy moves the branch back to its tip"; fi
}

test_refuses_non_fast_forward_pull() {
	local repo other remote
	repo=$(new_repo)
	remote=$(git -C "$repo" remote get-url origin)
	other="$(mktemp -d "$TMP/other.XXXXXX")"
	git clone -q "$remote" "$other"
	git_config "$other"
	echo remote >"$other/remote.txt"
	git -C "$other" add -A
	git -C "$other" commit -qm remote
	git -C "$other" push -q origin main
	echo local >"$repo/local.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm local
	new_scenario
	run_deploy "$repo"
	assert_nonzero "diverged pull is refused"
	assert_out_contains "fast-forward refusal is visible" "fast-forward"
	assert_calls_not_contains "diverged pull never starts containers" "docker compose up"
}

test_refuses_unpushed_local_commit() {
	local repo
	repo=$(new_repo)
	echo local >"$repo/local.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm local
	new_scenario
	run_deploy "$repo"
	assert_nonzero "unpushed local commit is refused"
	assert_out_contains "refusal names the upstream" "not on origin/main"
	assert_out_contains "refusal says what to do" "push or reset first"
	assert_calls_not_contains "unpushed commit never builds" "docker compose up"
}

test_deploys_pushed_feature_branch() {
	local repo sha
	repo=$(new_repo)
	git -C "$repo" checkout -q -b feature
	git -C "$repo" push -q -u origin feature
	sha=$(git -C "$repo" rev-parse --short HEAD)
	new_scenario
	run_deploy "$repo"
	assert_status 0 "pushed feature branch deploys"
	assert_calls_contains "feature branch deploys the stack" "docker compose up -d --no-build --remove-orphans"
	assert_env_contains "feature branch tags its own SHA" "GIT_SHA=$sha"
}

test_make_build_arm64() {
	local repo sha
	repo=$(new_repo)
	sha=$(git -C "$repo" rev-parse --short HEAD)
	new_scenario
	run_make "$repo" build-arm64
	assert_status 0 "make build-arm64 succeeds"
	assert_calls_contains "make build-arm64 builds every compose image" "docker compose build"
	assert_env_contains "make build-arm64 targets arm64" "DOCKER_DEFAULT_PLATFORM=linux/arm64"
	assert_env_contains "make build-arm64 tags with the SHA" "GIT_SHA=$sha"
}

test_make_prune_images() {
	local repo sha
	repo=$(new_repo)
	sha=$(git -C "$repo" rev-parse --short HEAD)
	new_scenario
	run_make "$repo" prune-images
	assert_status 0 "make prune-images succeeds"
	assert_calls_contains "make prune-images reads the image inventory" "docker image ls"
	assert_calls_not_contains "make prune-images keeps the deployed set" "docker image rmi clanka/assistant:$sha"
}

test_prunes_old_images_after_health() {
	local repo sha
	repo=$(new_repo)
	sha=$(git -C "$repo" rev-parse --short HEAD)
	new_scenario
	printf 'clanka/assistant|%s|aaaaaaaaaaaa|2026-01-03 00:00:00 +0000 UTC\n' "$sha" >"$SCENARIO/images-list"
	printf 'clanka/assistant|abcdef1|bbbbbbbbbbbb|2026-01-01 00:00:00 +0000 UTC\n' >>"$SCENARIO/images-list"
	DEPLOY_KEEP_IMAGES=1 run_deploy "$repo"
	assert_status 0 "a deploy that prunes succeeds"
	assert_calls_contains "an old SHA tag is removed" "docker image rmi clanka/assistant:abcdef1"
	assert_calls_not_contains "the deployed SHA tag is kept" "docker image rmi clanka/assistant:$sha"
	assert_calls_order "pruning runs after the health wait" "docker compose ps -a -q assistant" "docker image rmi clanka/assistant:abcdef1"
	assert_out_contains "the deploy reports the removal" "removed clanka/assistant:abcdef1"
	assert_out_contains "the deploy still reports success" "deployed $sha"
}

test_prune_rmi_failure_does_not_fail_deploy() {
	local repo sha
	repo=$(new_repo)
	sha=$(git -C "$repo" rev-parse --short HEAD)
	new_scenario
	printf 'clanka/assistant|%s|aaaaaaaaaaaa|2026-01-03 00:00:00 +0000 UTC\n' "$sha" >"$SCENARIO/images-list"
	printf 'clanka/assistant|abcdef2|bbbbbbbbbbbb|2026-01-01 00:00:00 +0000 UTC\n' >>"$SCENARIO/images-list"
	printf 'clanka/assistant:abcdef2\n' >"$SCENARIO/rmi-fails"
	DEPLOY_KEEP_IMAGES=1 run_deploy "$repo"
	assert_status 0 "a failed rmi leaves the deploy green"
	assert_out_contains "the rmi failure is a warning" "could not remove clanka/assistant:abcdef2"
	assert_out_contains "the deploy still reports success" "deployed $sha"
}

test_prune_script_failure_does_not_fail_deploy() {
	local repo sha
	repo=$(new_repo)
	sha=$(git -C "$repo" rev-parse --short HEAD)
	new_scenario
	: >"$SCENARIO/image-ls-fails"
	run_deploy "$repo"
	assert_status 0 "an inventory failure leaves the deploy green"
	assert_out_contains "the deploy names the tolerated prune failure" "image pruning failed; the deployment is still healthy"
	assert_out_contains "the deploy still reports success" "deployed $sha"
}

test_does_not_prune_when_health_fails() {
	local repo
	repo=$(new_repo)
	new_scenario
	echo unhealthy >"$SCENARIO/health/default"
	DEPLOY_HEALTH_TIMEOUT=30 run_deploy "$repo"
	assert_nonzero "a failed health wait still fails the deploy"
	assert_calls_not_contains "a failed deploy does not list images" "docker image ls"
	assert_calls_not_contains "a failed deploy does not remove images" "docker image rmi"
}

test_refuses_non_writable_exports() {
	local repo
	repo=$(new_repo)
	new_scenario
	# A previous `docker compose up` can leave ./exports root-owned; mkdir -p
	# will not repair it, so deploy must fail with the exact remediation
	# before any build runs. Root can write regardless of mode, so skip there.
	if [[ "$(id -u)" == "0" ]]; then
		skip "running as root: a non-writable exports cannot be created"
		return
	fi
	mkdir -p "$repo/exports"
	chmod 0555 "$repo/exports"
	run_deploy "$repo"
	assert_nonzero "non-writable exports is refused"
	assert_out_contains "non-writable exports names the chown fix" "sudo chown -R $(id -u):$(id -g) exports"
}

test_deploy_uses_published_images() {
	local repo sha
	repo=$(new_repo)
	sha=$(git -C "$repo" rev-parse --short HEAD)
	new_scenario
	: >"$SCENARIO/local-images"
	run_deploy "$repo"
	assert_status 0 "deploy with a published image succeeds"
	assert_calls_contains "deploy pulls the image by its content key" "docker pull --quiet ghcr.io/jairik/clanka-bot/assistant:key-"
	assert_calls_contains "the pulled image runs under its key tag" "docker tag ghcr.io/jairik/clanka-bot/assistant:key-"
	assert_calls_contains "the pulled image also gets the deploy SHA tag" "clanka/assistant:$sha"
	if grep -q '^CLANKA_TAG_ASSISTANT=key-[0-9a-f]\{24\}$' "$SCENARIO/env"; then pass; else fail "compose runs the key tag"; fi
	assert_calls_not_contains "a published image is never rebuilt" "compose build"
	assert_calls_order "images are ready before compose up" "docker pull" "docker compose up"
}

test_deploy_builds_an_unpublished_image() {
	local repo
	repo=$(new_repo)
	new_scenario
	: >"$SCENARIO/local-images"
	touch "$SCENARIO/pull-fails"
	run_deploy "$repo"
	assert_status 0 "a missing published image still deploys"
	assert_out_contains "deploy says why it builds" "no published assistant image"
	assert_calls_contains "deploy builds only the missing service" "docker compose build assistant"
	assert_calls_order "the build happens before compose up" "docker compose build" "docker compose up"
}

test_deploy_without_registry_builds_everything() {
	local repo
	repo=$(new_repo)
	new_scenario
	: >"$SCENARIO/local-images"
	DEPLOY_REGISTRY="" run_deploy "$repo"
	assert_status 0 "registry-less deploy succeeds"
	assert_calls_not_contains "no registry means no pull" "docker pull"
	assert_calls_contains "every service builds on the host" "docker compose build assistant"
}

test_deploy_reuses_a_local_key_image() {
	local repo key sha
	repo=$(new_repo)
	sha=$(git -C "$repo" rev-parse --short HEAD)
	new_scenario
	key="$(cd "$repo" && STUB_DOCKER_DIR="$SCENARIO" PATH="$STUB_BIN:$PATH" python3 -I scripts/image-keys.py | awk '{print $2}')"
	printf 'clanka/assistant:key-%s\n' "$key" >"$SCENARIO/local-images"
	run_deploy "$repo"
	assert_status 0 "deploy with the image already on the host succeeds"
	assert_out_contains "deploy says it reuses the local image" "reusing local assistant image"
	assert_calls_not_contains "an image already on the host is not pulled" "docker pull"
	assert_calls_not_contains "an image already on the host is not built" "compose build"
	assert_calls_contains "the reused image is still recorded under the SHA" "docker tag clanka/assistant:key-$key clanka/assistant:$sha"
	assert_env_contains "compose runs the unchanged key tag" "CLANKA_TAG_ASSISTANT=key-$key"
}

test_rollback_uses_the_sha_tag_without_key_tags() {
	local repo first short before
	repo=$(new_repo)
	first=$(git -C "$repo" rev-parse HEAD)
	short=$(git -C "$repo" rev-parse --short "$first")
	echo two >"$repo/second.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm second
	before=$(git -C "$repo" rev-parse HEAD)
	new_scenario
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/images"
	printf 'clanka/assistant:%s\n' "$short" >"$SCENARIO/local-images"
	# A stale content-key tag from an earlier deploy must not survive into the
	# rollback: Compose has to run clanka/<service>:$sha directly.
	export CLANKA_TAG_ASSISTANT=key-stale
	run_deploy "$repo" "$first"
	unset CLANKA_TAG_ASSISTANT
	assert_status 0 "rollback with only the SHA tag succeeds"
	assert_env_contains "rollback clears every content-key tag" "CLANKA_TAG_ASSISTANT="
	assert_calls_not_contains "rollback never creates a content-key tag" "docker tag "
	assert_calls_contains "rollback starts from the SHA image without building" "docker compose up -d --no-build --remove-orphans"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$first" ]]; then pass; else fail "rollback checks out the requested commit"; fi
	if [[ "$before" != "$first" ]] && [[ -n "$before" ]]; then pass; else fail "fixture did not have two commits"; fi
}

test_same_commit_and_args_give_the_same_key() {
	local repo first second third
	repo=$(new_repo)
	new_scenario
	first="$(cd "$repo" && STUB_DOCKER_DIR="$SCENARIO" PATH="$STUB_BIN:$PATH" python3 -I scripts/image-keys.py)"
	echo unrelated >"$repo/tracked.txt"
	git -C "$repo" commit -qam "outside the build context"
	second="$(cd "$repo" && STUB_DOCKER_DIR="$SCENARIO" PATH="$STUB_BIN:$PATH" python3 -I scripts/image-keys.py)"
	echo 'FROM busybox' >"$repo/assistant/Dockerfile"
	git -C "$repo" commit -qam "inside the build context"
	third="$(cd "$repo" && STUB_DOCKER_DIR="$SCENARIO" PATH="$STUB_BIN:$PATH" python3 -I scripts/image-keys.py)"
	if [[ "$first" == assistant\ * && "$first" == "$second" ]]; then pass; else fail "a change outside the context keeps the key: '$first' vs '$second'"; fi
	if [[ "$second" != "$third" ]]; then pass; else fail "a change inside the context must change the key"; fi
}

# A UI-only source change must keep the assistant's running image tag.
test_dashboard_change_only_updates_its_image_key() {
	local repo before after
	repo=$(new_repo)
	new_scenario
	mkdir -p "$repo/assistant/web"
	echo 'FROM scratch' >"$repo/assistant/web/Dockerfile.web"
	echo 'old dashboard' >"$repo/assistant/web/index.html"
	git -C "$repo" add assistant/web
	git -C "$repo" commit -qm "initial dashboard"
	printf '%s\n' '{"services":{"assistant":{"build":{"context":"assistant","dockerfile":"Dockerfile"}},"dashboard-web":{"build":{"context":"assistant","dockerfile":"web/Dockerfile.web"}}}}' >"$SCENARIO/config.json"
	before="$(cd "$repo" && STUB_DOCKER_DIR="$SCENARIO" PATH="$STUB_BIN:$PATH" python3 -I scripts/image-keys.py)"
	echo 'new dashboard' >"$repo/assistant/web/index.html"
	git -C "$repo" commit -qam "dashboard-only change"
	after="$(cd "$repo" && STUB_DOCKER_DIR="$SCENARIO" PATH="$STUB_BIN:$PATH" python3 -I scripts/image-keys.py)"
	[[ "$(printf '%s\n' "$before" | grep '^assistant ')" == "$(printf '%s\n' "$after" | grep '^assistant ')" ]] &&
		pass || fail "a web-only file changed the assistant image key"
	[[ "$(printf '%s\n' "$before" | grep '^dashboard-web ')" != "$(printf '%s\n' "$after" | grep '^dashboard-web ')" ]] &&
		pass || fail "a web-only file did not change the dashboard image key"
}

test_deploy_runs_smoke_turn() {
	local repo
	repo=$(new_repo)
	new_scenario
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "smoke: ok route=fast_path tool=time.now routing=10ms tool=2ms reply=test"
exit 0
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" commit -qam "smoke stub"
	git -C "$repo" push -q origin main
	run_deploy "$repo"
	assert_status 0 "deploy with successful smoke succeeds"
	assert_out_contains "smoke turn ran" "running post-deploy smoke turn"
	assert_out_contains "smoke turn output printed" "smoke: ok route=fast_path"
}

test_deploy_smoke_failure_fails_deploy() {
	local repo
	repo=$(new_repo)
	new_scenario
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "smoke: error: pipeline fell through" >&2
echo "smoke: response body: {\"route\":\"agent_path\"}" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" commit -qam "failing smoke stub"
	git -C "$repo" push -q origin main
	run_deploy "$repo"
	assert_nonzero "deploy with failed smoke fails"
	assert_out_contains "smoke failure is reported" "post-deploy smoke turn failed"
	[[ ! -e "$repo/.git/deployed-sha" ]] && pass || fail "failed smoke must not record a deployed SHA"
	assert_out_contains "response body is in log" "smoke: response body: {\"route\":\"agent_path\"}"
}

test_deploy_smoke_disabled_skips() {
	local repo
	repo=$(new_repo)
	new_scenario
	cat >"$repo/scripts/smoke.sh" <<'EOF'
#!/bin/sh
echo "should not be called" >&2
exit 1
EOF
	chmod +x "$repo/scripts/smoke.sh"
	git -C "$repo" commit -qam "broken smoke stub"
	git -C "$repo" push -q origin main
	DEPLOY_SMOKE=0 run_deploy "$repo"
	assert_status 0 "deploy with DEPLOY_SMOKE=0 succeeds"
	assert_out_not_contains "smoke turn did not run" "running post-deploy smoke turn"
}

run_test() {
	local name=$1
	printf '== %s\n' "$name"
	"$name"
}

run_test test_help
run_test test_refuses_dirty_worktree
run_test test_deploys_current_branch
run_test test_deploy_refuses_a_running_voice_owner
run_test test_make_up_refuses_a_running_voice_owner
run_test test_deploys_behind_upstream
run_test test_waits_for_every_service
run_test test_provisions_the_receiver_before_compose_up
run_test test_deploy_without_spotify_key_skips_receiver
run_test test_deploy_with_spotify_key_enables_profile
run_test test_receiver_preserves_selected_profiles
run_test test_make_up_runs_optional_setup_without_key
run_test test_rollback_removes_orphans_from_a_newer_service_set
run_test test_rollback_stops_staged_audio_owners_before_the_legacy_stack
run_test test_rollback_validates_the_spotify_image_before_stopping
run_test test_rollback_receiver_setup_failure_stops_before_the_audio_handoff
run_test test_rollback_restarts_stopped_audio_owners_when_up_fails
run_test test_rollback_does_not_restart_audio_owners_beside_a_running_assistant
run_test test_rollback_preserves_staged_containers_and_stops_new_assistant_on_partial_up
run_test test_rollback_recovers_staged_audio_when_smoke_fails
run_test test_rollback_restores_staged_dependencies_before_restarting_voice
run_test test_rollback_does_not_restart_voice_if_dependency_recovery_fails
run_test test_rollback_fails_closed_before_stopping_when_assistant_preflight_fails
run_test test_rollback_restores_dependencies_even_when_no_staged_owner_was_stopped
run_test test_rollback_abort_reuses_captured_dev_tags_with_pull_never
run_test test_rollback_fails_closed_when_original_service_inventory_fails
run_test test_rollback_between_two_voice_revisions_reconciles_voice_image_on_abort
run_test test_rollback_refuses_foreign_project_audio_owner_without_stopping_it
run_test test_rollback_fails_before_checkout_when_running_image_id_cannot_be_captured
run_test test_voice_rollback_refuses_foreign_voice_owner
run_test test_rollback_abort_fails_closed_when_recovery_override_cannot_be_created
run_test test_legacy_to_legacy_rollback_abort_reconciles_original_assistant
run_test test_rollback_auto_carries_running_lights_profile_into_compatible_target
run_test test_rollback_rejects_short_sha256_and_preserves_originally_stopped_deps
run_test test_recovery_compose_separators
run_test test_legacy_to_legacy_rollback_abort_restores_embed_before_assistant
run_test test_rollback_lights_profile_honors_compose_env_and_strips_lights_for_legacy
run_test test_rollback_refuses_silent_smoke_skip_without_explicit_opt_out
run_test test_rollback_dependency_list_matches_real_voice_compose_services
run_test test_reports_timeout_with_diagnostics
run_test test_reports_unhealthy_service
run_test test_cold_start_grace_then_healthy
run_test test_crash_loop_fails_immediately
run_test test_health_checks_an_expected_service_that_exited
run_test test_warns_when_pulse_socket_missing
run_test test_rollback_reuses_images_without_build
run_test test_rollback_refuses_missing_image
run_test test_rollback_refuses_unknown_commit
run_test test_rollback_refuses_dirty_worktree
run_test test_default_deploy_recovers_from_detached_rollback
run_test test_refuses_non_fast_forward_pull
run_test test_refuses_unpushed_local_commit
run_test test_refuses_non_writable_exports
run_test test_deploys_pushed_feature_branch
run_test test_make_build_arm64
run_test test_make_prune_images
run_test test_prunes_old_images_after_health
run_test test_prune_rmi_failure_does_not_fail_deploy
run_test test_prune_script_failure_does_not_fail_deploy
run_test test_does_not_prune_when_health_fails
run_test test_deploy_uses_published_images
run_test test_deploy_builds_an_unpublished_image
run_test test_deploy_without_registry_builds_everything
run_test test_deploy_reuses_a_local_key_image
run_test test_rollback_uses_the_sha_tag_without_key_tags
run_test test_same_commit_and_args_give_the_same_key
run_test test_dashboard_change_only_updates_its_image_key
run_test test_deploy_runs_smoke_turn
run_test test_deploy_smoke_failure_fails_deploy
run_test test_deploy_smoke_disabled_skips

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]
