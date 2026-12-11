#!/usr/bin/env bash
# Black-box tests for scripts/deploy-watch.sh.
#
# No network and no Docker: `docker` and `curl` are scripted doubles on PATH,
# while git is real, with a bare "origin" so fetches and HEAD comparisons mean
# something. The CI gate reads a JSON fixture written by each case.
set -uo pipefail

TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TESTS_DIR/../.." && pwd)"
WATCH_SRC="$REPO_ROOT/scripts/deploy-watch.sh"
DEPLOY_SRC="$REPO_ROOT/scripts/deploy.sh"

TMP_BASE="${TMPDIR:-/tmp/opencode}"
mkdir -p "$TMP_BASE"
TMP="$(mktemp -d "$TMP_BASE/deploy-watch-test.XXXXXX")"
STUB_BIN="$TMP/bin"
mkdir -p "$STUB_BIN"
trap 'rm -rf "$TMP"' EXIT

PASS=0
FAIL=0
STATUS=0
OUT=""
SCENARIO=""
NEW_SHA=""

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

# Just enough Docker CLI for deploy.sh: version probe, service list, ps -q,
# inspect for health and compose up. Every call is recorded.
write_docker_stub() {
	cat >"$STUB_BIN/docker" <<'STUB'
#!/usr/bin/env bash
set -uo pipefail
dir="${STUB_DOCKER_DIR:?STUB_DOCKER_DIR is required}"
printf 'docker %s\n' "$*" >>"$dir/calls"
printf 'GIT_SHA=%s\n' "${GIT_SHA-}" >>"$dir/env"

cmd="${1:-}"
shift || true
case "$cmd" in
compose)
	sub="${1:-}"
	shift || true
	case "$sub" in
	version) echo "Docker Compose version v2.test" ;;
	config)
		case "${1:-}" in
		--services) cat "$dir/services" ;;
		--images) cat "$dir/images" 2>/dev/null || true ;;
		*) echo "services: {}" ;;
		esac
		;;
	ps)
		while [[ "${1:-}" == "--status" ]]; do
			shift 2
		done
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
			# drops orphans and profiled services whose profile is inactive.
			grep -xF -f "$dir/services" "$dir/containers" 2>/dev/null || true
		elif [[ "$quiet" -eq 1 && -n "$svc" ]]; then
			if [[ "$svc" == "voice" && -f "$dir/voice-running" ]]; then
				echo "cid-voice"
			elif grep -qxF "$svc" "$dir/containers" 2>/dev/null ||
				{ [[ "$all" -eq 1 ]] && grep -qxF "$svc" "$dir/all-containers" 2>/dev/null; }; then
				echo "cid-$svc"
			fi
		else
			echo "stub compose ps"
		fi
		;;
	up)
		if [[ -f "$dir/up-fail" ]]; then
			echo "stub compose up failed" >&2
			exit 1
		fi
		echo "stub compose up ok"
		;;
	logs) echo "stub logs" ;;
	*) echo "stub compose $sub" ;;
	esac
	;;
exec)
	printf 'docker-exec %s\n' "$*" >>"$dir/exec-calls"
	if [[ -f "$dir/voice-busy-body" ]]; then
		cat "$dir/voice-busy-body"
		exit 0
	fi
	exit 1
	;;
inspect)
	if [[ "$*" == *".Config.Env"* && -f "$dir/voice-env" ]]; then
		cat "$dir/voice-env"
		exit 0
	fi
	echo healthy
	;;
ps)
	svc=""
	fmt=""
	for arg in "$@"; do
		case "$arg" in
		label=com.docker.compose.service=*) svc="${arg##*=}" ;;
		*com.docker.compose.project*) fmt="project" ;;
		*com.docker.compose.service*) fmt="service" ;;
		esac
	done
	own_proj="${COMPOSE_PROJECT_NAME:-$(basename "$PWD" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9_-]//g')}"
	if [[ -n "$svc" ]]; then
		if grep -qxF "$svc" "$dir/containers" 2>/dev/null; then
			if [[ "$fmt" == "project" ]]; then
				echo "$own_proj"
			else
				echo "$svc"
			fi
		fi
	elif [[ "$fmt" == "service" ]]; then
		cat "$dir/containers" 2>/dev/null || true
	fi
	;;
*) echo "stub docker $cmd $*" ;;
esac
STUB
	chmod +x "$STUB_BIN/docker"
}

# Serves a per-scenario JSON body, or fails like curl does for a non-2xx.
write_curl_stub() {
	cat >"$STUB_BIN/curl" <<'STUB'
#!/usr/bin/env bash
set -uo pipefail
dir="${STUB_CURL_DIR:?STUB_CURL_DIR is required}"
printf 'curl %s\n' "$*" >>"$dir/curl-calls"
# The Assistant's busy probe: refused (curl exit 7) unless a case scripts it.
# An unset DEPLOY_WATCH_BUSY_URL probes the voice bridge first, so the default
# hosts are distinct fixtures and the legacy explicit URL keeps the old body.
for last; do :; done
if [[ "$last" == */busy ]]; then
	case "$last" in
	*:8789/busy) body="$dir/voice-busy-body" ;;
	*:8080/busy) body="$dir/assistant-busy-body" ;;
	*) body="$dir/busy-body" ;;
	esac
	[[ -f "$body" ]] || exit 7
	cat "$body"
	exit 0
fi
if [[ -f "$dir/curl-fail" ]]; then
	echo "curl: (22) The requested URL returned error: 503" >&2
	exit 22
fi
# Move the test remote while the watcher is checking the earlier commit.
if [[ -f "$dir/advance-during-ci" ]]; then
	mapfile -t advance <"$dir/advance-during-ci"
	git --git-dir="${advance[0]}" update-ref refs/heads/main "${advance[1]}"
	rm "$dir/advance-during-ci"
fi
cat "$dir/curl-body" 2>/dev/null || printf '{"total_count":0,"check_runs":[]}\n'
STUB
	chmod +x "$STUB_BIN/curl"
}

write_docker_stub
write_curl_stub

new_scenario() {
	SCENARIO="$(mktemp -d "$TMP/scenario.XXXXXX")"
	# Each scenario starts with the watcher's own default settle window; a test
	# that cares sets WATCH_MIN_AGE before calling run_watch.
	WATCH_MIN_AGE=""
	WATCH_BUSY_URL="http://assistant.test/busy"
	unset WATCH_VOICE_PORT
	printf 'assistant\n' >"$SCENARIO/services"
	printf 'assistant\n' >"$SCENARIO/containers"
	printf 'clanka/assistant:test\n' >"$SCENARIO/images"
	: >"$SCENARIO/calls"
	: >"$SCENARIO/env"
	: >"$SCENARIO/curl-calls"
	set_ci_green
}

set_ci_green() {
	printf '{"total_count":1,"check_runs":[{"status":"completed","conclusion":"success"}]}\n' \
		>"$SCENARIO/curl-body"
}

set_ci_pending() {
	printf '{"total_count":1,"check_runs":[{"status":"in_progress","conclusion":null}]}\n' \
		>"$SCENARIO/curl-body"
}

set_ci_red() {
	printf '{"total_count":2,"check_runs":[{"status":"completed","conclusion":"success"},{"status":"completed","conclusion":"failure"}]}\n' \
		>"$SCENARIO/curl-body"
}

set_ci_none() {
	printf '{"total_count":0,"check_runs":[]}\n' >"$SCENARIO/curl-body"
}

git_config() {
	git -C "$1" config user.email "deploy-watch-test@example.com"
	git -C "$1" config user.name "deploy watch test"
}

# Build a scratch checkout with a bare "origin". Pass "stub-deploy" to commit
# a deploy.sh that exits 0 without moving HEAD.
new_repo() {
	local repo remote
	repo="$(mktemp -d "$TMP/repo.XXXXXX")"
	mkdir -p "$repo/scripts/lib"
	cp "$WATCH_SRC" "$repo/scripts/deploy-watch.sh"
	cp "$REPO_ROOT/scripts/lib/dotenv.sh" "$repo/scripts/lib/dotenv.sh"
	if [[ "${1:-}" == "stub-deploy" ]]; then
		printf '#!/usr/bin/env bash\nexit 0\n' >"$repo/scripts/deploy.sh"
	else
		cp "$DEPLOY_SRC" "$repo/scripts/deploy.sh"
	fi
	cp "$REPO_ROOT/scripts/soloist-setup.sh" "$repo/scripts/soloist-setup.sh"
	chmod +x "$repo/scripts/deploy-watch.sh" "$repo/scripts/deploy.sh"
	printf 'exports/\n.env\n' >"$repo/.gitignore"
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

# Land a new commit on origin/main (via a second clone) and record its full SHA
# in NEW_SHA. The local checkout deliberately stays behind. The commit is dated
# `age` seconds in the past (default 20 minutes) so the settle window treats it
# as settled: pass 0 for a merge that just happened, or a negative age to fake a
# clock that runs behind the committer.
advance_origin() {
	local repo=$1 age=${2:-1200} remote other when
	when="$(date -R -d "@$(($(date +%s) - age))")"
	remote="$(git -C "$repo" remote get-url origin)"
	other="$(mktemp -d "$TMP/other.XXXXXX")"
	git clone -q "$remote" "$other"
	git_config "$other"
	echo "advance-$RANDOM-$$" >"$other/advance-$(date +%s%N).txt"
	git -C "$other" add -A
	GIT_AUTHOR_DATE="$when" GIT_COMMITTER_DATE="$when" \
		git -C "$other" commit -qm "advance origin"
	git -C "$other" push -q origin main
	NEW_SHA="$(git -C "$other" rev-parse HEAD)"
}

run_watch() {
	local repo=$1
	shift
	local busy_url="${WATCH_BUSY_URL-http://assistant.test/busy}"
	OUT="$TMP/output.$$"
	(
		cd "$repo" || exit 99
		export STUB_DOCKER_DIR="$SCENARIO"
		export STUB_CURL_DIR="$SCENARIO"
		export PATH="$STUB_BIN:$PATH"
		export DEPLOY_WATCH_LOCK="$SCENARIO/watch.lock"
		export DEPLOY_WATCH_API="http://api.test"
		export DEPLOY_WATCH_REPO="example/clanka-bot"
		export DEPLOY_WATCH_MIN_AGE="${WATCH_MIN_AGE-}"
		export DEPLOY_HEALTH_TIMEOUT="${DEPLOY_HEALTH_TIMEOUT:-5}"
		export DEPLOY_POLL_INTERVAL="0.1"
		if [[ -n "${WATCH_VOICE_PORT+x}" ]]; then
			export CLANKA_VOICE_BUSY_PORT="$WATCH_VOICE_PORT"
		else
			unset CLANKA_VOICE_BUSY_PORT
		fi
		if [[ "$busy_url" == "__UNSET__" ]]; then
			unset DEPLOY_WATCH_BUSY_URL
		else
			export DEPLOY_WATCH_BUSY_URL="$busy_url"
		fi
		bash scripts/deploy-watch.sh "$@"
	) >"$OUT" 2>&1
	STATUS=$?
}

assert_status() {
	local want=$1 desc=$2
	if [[ "$STATUS" == "$want" ]]; then pass; else fail "$desc: exit $STATUS, want $want"; fi
}

assert_nonzero_status() {
	local desc=$1
	if [[ "$STATUS" -ne 0 ]]; then pass; else fail "$desc: expected a non-zero exit"; fi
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

assert_calls_empty() {
	local desc=$1
	if [[ ! -s "$SCENARIO/calls" ]]; then pass; else fail "$desc: docker was called: $(tr '\n' ';' <"$SCENARIO/calls")"; fi
}

assert_curl_empty() {
	local desc=$1
	if [[ ! -s "$SCENARIO/curl-calls" ]]; then pass; else fail "$desc: curl was called: $(tr '\n' ';' <"$SCENARIO/curl-calls")"; fi
}

assert_env_contains() {
	local desc=$1 needle=$2
	if grep -qxF -- "$needle" "$SCENARIO/env"; then pass; else fail "$desc: docker env lacks '$needle'"; fi
}

assert_curl_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$SCENARIO/curl-calls"; then pass; else fail "$desc: curl calls lack '$needle'"; fi
}

assert_curl_not_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$SCENARIO/curl-calls"; then fail "$desc: curl calls unexpectedly contain '$needle'"; else pass; fi
}

test_help() {
	local repo
	repo=$(new_repo)
	new_scenario
	run_watch "$repo" --help
	assert_status 0 "help exits zero"
	assert_out_contains "help prints usage" "Usage: scripts/deploy-watch.sh"
	assert_calls_empty "help does not touch docker"
}

test_unknown_flag() {
	local repo
	repo=$(new_repo)
	new_scenario
	run_watch "$repo" --nonsense
	assert_status 2 "unknown flag exits two"
	assert_calls_empty "unknown flag does not touch docker"
}

test_no_new_commit() {
	local repo
	repo=$(new_repo)
	new_scenario
	run_watch "$repo"
	assert_status 0 "first poll establishes deployed state"
	assert_calls_contains "unknown deployed state triggers a deploy" "docker compose up"
	new_scenario
	run_watch "$repo"
	assert_status 0 "up-to-date poll exits zero"
	assert_out_contains "up-to-date poll says so" "already deployed"
	assert_calls_empty "up-to-date poll never reaches docker"
}

test_ci_green_deploys() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	run_watch "$repo"
	assert_status 0 "green deploy succeeds"
	assert_out_contains "green CI is reported" "CI is green for $short"
	assert_curl_contains "CI gate queries the new commit" "commits/$NEW_SHA/check-runs"
	assert_calls_contains "green deploy builds the stack" "docker compose up -d --no-build --remove-orphans"
	assert_env_contains "images are tagged with the new SHA" "GIT_SHA=$short"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$NEW_SHA" ]]; then pass; else fail "deploy moves HEAD to origin/main"; fi
}

test_ci_failed_deploy_is_reported() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	: >"$SCENARIO/up-fail"
	run_watch "$repo"
	if [[ "$STATUS" != 0 ]]; then pass; else fail "failed deploy must exit non-zero, got $STATUS"; fi
	assert_out_contains "failed deploy names the sha" "deploy of"
	assert_out_contains "failed deploy says it failed" "failed"
	assert_out_not_contains "failed deploy is not reported as success" "deployed "
	# HEAD has advanced but the failed attempt never became the deployed SHA.
	[[ "$(git -C "$repo" rev-parse HEAD)" == "$NEW_SHA" && ! -e "$repo/.git/deployed-sha" ]] && pass ||
		fail "failed deploy should advance HEAD without recording success"
	new_scenario
	run_watch "$repo"
	assert_status 0 "same commit succeeds on the next tick"
	assert_calls_contains "retry starts containers" "docker compose up"
	[[ "$(cat "$repo/.git/deployed-sha")" == "$NEW_SHA" ]] && pass || fail "retry records the full deployed SHA"
}

test_deploys_the_ci_checked_sha_even_if_origin_advances() {
	local repo remote approved latest
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	approved=$NEW_SHA
	advance_origin "$repo"
	latest=$NEW_SHA
	remote="$(git -C "$repo" remote get-url origin)"
	git --git-dir="$remote" update-ref refs/heads/main "$approved" "$latest"
	printf '%s\n' "$remote" "$latest" >"$SCENARIO/advance-during-ci"
	run_watch "$repo"
	assert_status 0 "deploy succeeds after origin advances"
	assert_curl_contains "CI checks the earlier SHA" "commits/$approved/check-runs"
	assert_env_contains "compose starts the approved SHA" "GIT_SHA=${approved:0:7}"
	[[ "$(git -C "$repo" rev-parse HEAD)" == "$approved" && "$(cat "$repo/.git/deployed-sha")" == "$approved" ]] &&
		pass || fail "HEAD and the deployed SHA must match the approved commit"
}

test_ci_pending_waits() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	set_ci_pending
	run_watch "$repo"
	assert_status 0 "pending CI is not an error"
	assert_out_contains "pending CI is logged" "still running"
	assert_calls_empty "pending CI never deploys"
}

test_ci_red_does_not_deploy() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	set_ci_red
	run_watch "$repo"
	assert_status 0 "red CI is not an error"
	assert_out_contains "red CI is logged" "CI is red"
	assert_calls_empty "red CI never replaces the running stack"
}

test_ci_disabled_deploys() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	set_ci_red
	DEPLOY_WATCH_CI=0 run_watch "$repo"
	assert_status 0 "deploy with CI gating off succeeds"
	assert_calls_contains "CI gating off still deploys" "docker compose up -d --no-build --remove-orphans"
	assert_out_not_contains "CI gating off skips the gate" "CI is red"
}

test_ci_unreachable_still_deploys() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	: >"$SCENARIO/curl-fail"
	run_watch "$repo"
	assert_status 0 "unreachable CI API is not fatal"
	assert_out_contains "unreachable CI API warns" "CI status request failed"
	assert_calls_contains "unreachable CI API still deploys" "docker compose up -d --no-build --remove-orphans"
}

test_ci_malformed_payload_still_deploys() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	printf 'not json at all\n' >"$SCENARIO/curl-body"
	run_watch "$repo"
	assert_status 0 "malformed CI payload is not fatal"
	assert_out_contains "malformed CI payload warns" "could not parse"
	assert_calls_contains "malformed CI payload still deploys" "docker compose up -d --no-build --remove-orphans"
}

test_no_ci_checks_warns_and_deploys() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	set_ci_none
	run_watch "$repo"
	assert_status 0 "no CI checks still deploys"
	assert_out_contains "no CI checks warns" "no CI checks reported"
	assert_calls_contains "no CI checks deploys anyway" "docker compose up -d --no-build --remove-orphans"
}

test_dirty_tree_is_left_alone() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	echo dirty >>"$repo/tracked.txt"
	run_watch "$repo"
	assert_status 0 "dirty tree is not an error"
	assert_out_contains "dirty tree is explained" "local changes"
	assert_calls_empty "dirty tree never deploys"
}

test_non_main_branch_is_left_alone() {
	local repo head
	repo=$(new_repo)
	new_scenario
	git -C "$repo" checkout -q -b feature
	git -C "$repo" push -q -u origin feature
	advance_origin "$repo"
	head="$(git -C "$repo" rev-parse HEAD)"
	run_watch "$repo"
	assert_status 0 "feature branch is not an error"
	assert_out_contains "feature branch is explained" "not origin/main; leaving it alone"
	assert_out_contains "feature branch names its own upstream" "upstream origin/feature"
	assert_calls_empty "feature branch never deploys"
	assert_curl_empty "feature branch is refused before the CI gate"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$head" ]]; then pass; else fail "feature branch keeps its commit"; fi
}

test_branch_without_upstream_is_left_alone() {
	local repo
	repo=$(new_repo)
	new_scenario
	git -C "$repo" checkout -q -b local-only
	advance_origin "$repo"
	run_watch "$repo"
	assert_status 0 "branch without an upstream is not an error"
	assert_out_contains "missing upstream is explained" "upstream none"
	assert_out_contains "missing upstream is not deployed" "not origin/main; leaving it alone"
	assert_calls_empty "branch without an upstream never deploys"
	assert_curl_empty "branch without an upstream is refused before the CI gate"
}

test_local_commit_ahead_is_left_alone() {
	local repo head
	repo=$(new_repo)
	new_scenario
	echo hotfix >>"$repo/tracked.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "local hotfix"
	head="$(git -C "$repo" rev-parse HEAD)"
	run_watch "$repo"
	assert_status 0 "ahead checkout is not an error"
	assert_out_contains "ahead checkout is explained" "checkout is not behind origin/main (local commits?); leaving it alone"
	assert_calls_empty "ahead checkout never deploys"
	assert_curl_empty "ahead checkout is refused before the CI gate"
	run_watch "$repo"
	assert_status 0 "ahead checkout stays quiet on the next tick"
	assert_out_contains "next tick explains itself again" "not behind origin/main (local commits?)"
	assert_calls_empty "next tick does not rebuild the same HEAD"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$head" ]]; then pass; else fail "ahead checkout keeps its local commit"; fi
	run_watch "$repo" --force
	assert_status 0 "forced ahead checkout is not an error"
	assert_out_contains "force does not override the ahead refusal" "not behind origin/main (local commits?)"
	assert_calls_empty "force does not rebuild an ahead checkout"
}

test_diverged_history_is_left_alone() {
	local repo head
	repo=$(new_repo)
	new_scenario
	echo local >>"$repo/tracked.txt"
	git -C "$repo" add -A
	git -C "$repo" commit -qm "local commit"
	advance_origin "$repo"
	head="$(git -C "$repo" rev-parse HEAD)"
	run_watch "$repo"
	assert_status 0 "diverged checkout is not an error"
	assert_out_contains "diverged checkout is explained" "checkout is not behind origin/main (local commits?); leaving it alone"
	assert_out_not_contains "diverged checkout never starts a deploy" "deploying "
	assert_calls_empty "diverged checkout never deploys"
	assert_curl_empty "diverged checkout is refused before the CI gate"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$head" ]]; then pass; else fail "diverged checkout keeps its local commit"; fi
}

test_success_without_a_deployed_record_is_an_error() {
	local repo target_short local_full
	repo=$(new_repo stub-deploy)
	new_scenario
	advance_origin "$repo"
	target_short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	local_full="$(git -C "$repo" rev-parse HEAD)"
	run_watch "$repo"
	if [[ "$STATUS" != 0 ]]; then pass; else fail "deploy that leaves HEAD behind must exit non-zero, got $STATUS"; fi
	assert_out_contains "mismatch is reported" "refusing to report success"
	assert_out_contains "mismatch names the missing record and expected SHA" \
		"deploy-watch: error: deploy returned 0 but recorded SHA is missing, expected $NEW_SHA"
	assert_out_not_contains "mismatch is not announced as deployed" "deploy-watch: deployed $target_short"
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$local_full" ]]; then pass; else fail "mismatch leaves HEAD alone"; fi
}

test_detached_rollback_recovers_when_origin_moves() {
	local repo first short
	repo=$(new_repo)
	first="$(git -C "$repo" rev-parse HEAD)"
	git -C "$repo" checkout -q --detach "$first"
	new_scenario
	advance_origin "$repo"
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	run_watch "$repo"
	assert_status 0 "detached checkout recovers and deploys"
	assert_out_contains "detached checkout is recovered" "detached HEAD; switching back to main"
	assert_calls_contains "recovered checkout builds the stack" "docker compose up -d --no-build --remove-orphans"
	assert_env_contains "recovered deploy tags the new SHA" "GIT_SHA=$short"
	if [[ "$(git -C "$repo" rev-parse --abbrev-ref HEAD)" == "main" ]]; then pass; else fail "recovered checkout is on main"; fi
	if [[ "$(git -C "$repo" rev-parse HEAD)" == "$NEW_SHA" ]]; then pass; else fail "recovered checkout reaches origin/main"; fi
}

test_dry_run_changes_nothing() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	run_watch "$repo" --dry-run
	assert_status 0 "dry run exits zero"
	assert_out_contains "dry run says what it would do" "would deploy"
	assert_calls_empty "dry run never deploys"
	if [[ "$(git -C "$repo" rev-parse HEAD)" != "$NEW_SHA" ]]; then pass; else fail "dry run leaves HEAD alone"; fi
}

test_lock_held_skips() {
	local repo holder
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo"
	(
		exec 8>"$SCENARIO/watch.lock"
		flock 8
		sleep 10
	) &
	holder=$!
	local waited=0
	while ((waited < 100)); do
		if ! flock -n "$SCENARIO/watch.lock" true 2>/dev/null; then break; fi
		sleep 0.05
		waited=$((waited + 1))
	done
	run_watch "$repo"
	assert_status 0 "busy lock is not an error"
	assert_out_contains "busy lock is logged" "another run is in progress"
	assert_calls_empty "busy lock never deploys"
	kill "$holder" 2>/dev/null || true
	wait "$holder" 2>/dev/null || true
}

test_force_deploys_when_current() {
	local repo sha
	repo=$(new_repo)
	new_scenario
	sha="$(git -C "$repo" rev-parse --short HEAD)"
	run_watch "$repo" --force
	assert_status 0 "forced deploy succeeds"
	assert_calls_contains "forced deploy rebuilds the stack" "docker compose up -d --no-build --remove-orphans"
	assert_env_contains "forced deploy tags the current SHA" "GIT_SHA=$sha"
	assert_out_contains "forced deploy names the SHA" "deploying $sha"
}

test_young_tip_waits_for_settle() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 0
	WATCH_MIN_AGE=5
	run_watch "$repo"
	assert_status 0 "young tip is not an error"
	assert_out_contains "young tip waits for the settle window" "waiting 300s for main to settle"
	assert_calls_empty "young tip never reaches docker"
	assert_curl_empty "young tip never asks CI"
	if [[ "$(git -C "$repo" rev-parse HEAD)" != "$NEW_SHA" ]]; then pass; else fail "young tip leaves HEAD alone"; fi
}

test_settled_tip_deploys() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	run_watch "$repo"
	assert_status 0 "settled tip deploys"
	assert_out_contains "settled tip is deployed" "deploying $short"
	assert_calls_contains "settled tip rebuilds the stack" "docker compose up -d --no-build --remove-orphans"
}

test_settle_window_can_be_disabled() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 0
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	WATCH_MIN_AGE=0
	run_watch "$repo"
	assert_status 0 "zero settle window deploys"
	assert_calls_contains "zero settle window rebuilds the stack" "docker compose up -d --no-build --remove-orphans"
	assert_env_contains "zero settle window tags the new SHA" "GIT_SHA=$short"
}

test_fresh_tip_deploys_by_default() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 0
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	run_watch "$repo"
	assert_status 0 "a fresh green tip deploys with no settle window"
	assert_out_contains "the fresh tip is deployed" "deploying $short"
}

test_busy_assistant_defers_the_deploy() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	printf '{"busy":true,"reasons":["music"]}\n' >"$SCENARIO/busy-body"
	run_watch "$repo"
	assert_status 0 "a busy assistant is not an error"
	assert_out_contains "the deferral names the reason" "audio owner is busy (music); deferring $short"
	assert_calls_empty "a busy assistant is never restarted"
	if [[ "$(git -C "$repo" rev-parse HEAD)" != "$NEW_SHA" ]]; then pass; else fail "a deferred deploy leaves HEAD alone"; fi
}

test_idle_assistant_deploys() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	printf '{"busy":false,"reasons":[]}\n' >"$SCENARIO/busy-body"
	run_watch "$repo"
	assert_status 0 "an idle assistant deploys"
	assert_curl_contains "the watcher asked whether the assistant is busy" "http://assistant.test/busy"
	assert_calls_contains "an idle assistant is restarted" "docker compose up -d --no-build --remove-orphans"
}

test_voice_busy_probe_defers_by_default() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	WATCH_BUSY_URL="__UNSET__"
	: >"$SCENARIO/voice-running"
	printf '{"busy":true,"reasons":["reply"]}\n' >"$SCENARIO/voice-busy-body"
	run_watch "$repo"
	assert_status 0 "a busy voice bridge is not an error"
	assert_out_contains "the voice deferral names the reason" "audio owner is busy (reply); deferring $short"
	grep -qF 'http://127.0.0.1:8789/busy' "$SCENARIO/exec-calls" && pass || fail "the running voice container is probed via docker exec"
	assert_curl_not_contains "the legacy assistant is not probed when voice answers" "127.0.0.1:8080/busy"
	assert_calls_not_contains "a busy voice bridge is never restarted" "docker compose up"
}

test_idle_voice_probe_deploys_without_legacy_probe() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	WATCH_BUSY_URL="__UNSET__"
	: >"$SCENARIO/voice-running"
	printf '{"busy":false,"reasons":[]}\n' >"$SCENARIO/voice-busy-body"
	run_watch "$repo"
	assert_status 0 "an idle voice bridge deploys"
	grep -qF 'http://127.0.0.1:8789/busy' "$SCENARIO/exec-calls" && pass || fail "the running voice container was probed"
	assert_curl_not_contains "the legacy fallback is not called" "127.0.0.1:8080/busy"
	assert_calls_contains "an idle voice bridge is restarted" "docker compose up -d --no-build --remove-orphans"
}

test_voice_probe_unreachable_falls_back_to_assistant() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	WATCH_BUSY_URL="__UNSET__"
	# No voice-running: falls back to curling the legacy assistant.
	printf '{"busy":true,"reasons":["music"]}\n' >"$SCENARIO/assistant-busy-body"
	run_watch "$repo"
	assert_status 0 "an unreachable voice probe is not an error"
	assert_out_contains "the legacy deferral still works" "audio owner is busy (music); deferring $short"
	assert_curl_contains "the legacy assistant was tried" "127.0.0.1:8080/busy"
	assert_calls_not_contains "the legacy busy report defers the deploy" "docker compose up"
}

test_both_busy_probes_unreachable_deploys() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	WATCH_BUSY_URL="__UNSET__"
	run_watch "$repo"
	assert_status 0 "both probes unreachable is not an error"
	assert_curl_contains "the legacy assistant was tried" "127.0.0.1:8080/busy"
	assert_calls_contains "unknown busy state deploys" "docker compose up -d --no-build --remove-orphans"
}

test_voice_busy_port_can_be_overridden() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	WATCH_BUSY_URL="__UNSET__"
	WATCH_VOICE_PORT=9999
	: >"$SCENARIO/voice-running"
	printf '{"busy":true,"reasons":["speaking"]}\n' >"$SCENARIO/voice-busy-body"
	run_watch "$repo"
	assert_status 0 "an overridden voice busy port is not an error"
	grep -qF 'http://127.0.0.1:9999/busy' "$SCENARIO/exec-calls" && pass || fail "the override port is used via docker exec"
	assert_out_contains "the deferral still names the reason" "audio owner is busy (speaking); deferring $short"
}

test_voice_busy_port_is_read_from_the_env_file() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	printf 'CLANKA_VOICE_BUSY_PORT=9876\n' >"$repo/.env"
	WATCH_BUSY_URL="__UNSET__"
	: >"$SCENARIO/voice-running"
	printf '{"busy":true,"reasons":["music"]}\n' >"$SCENARIO/voice-busy-body"
	run_watch "$repo"
	assert_status 0 "a voice busy port from .env is not an error"
	grep -qF 'http://127.0.0.1:9876/busy' "$SCENARIO/exec-calls" &&
		pass || fail "the .env CLANKA_VOICE_BUSY_PORT was not honoured"
	assert_out_contains "the .env deferral names the reason" "audio owner is busy (music); deferring $short"
}

test_process_environment_port_wins_over_the_env_file() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	printf 'CLANKA_VOICE_BUSY_PORT=9876\n' >"$repo/.env"
	WATCH_BUSY_URL="__UNSET__"
	WATCH_VOICE_PORT=9998
	: >"$SCENARIO/voice-running"
	printf '{"busy":true,"reasons":["speaking"]}\n' >"$SCENARIO/voice-busy-body"
	run_watch "$repo"
	assert_status 0 "an exported busy port wins without an error"
	if grep -qF 'http://127.0.0.1:9998/busy' "$SCENARIO/exec-calls"; then
		pass
	else
		fail "the process-environment port must win over .env, like Compose"
	fi
	assert_out_contains "the deferral still names the reason" "audio owner is busy (speaking); deferring $short"
}

test_legacy_busy_port_is_read_from_the_env_file() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	printf 'ASSISTANT_HTTP_PORT=9090\n' >"$repo/.env"
	WATCH_BUSY_URL="__UNSET__"
	# No running voice container: the legacy fallback must use the .env port.
	printf '{"busy":true,"reasons":["reply"]}\n' >"$SCENARIO/busy-body"
	run_watch "$repo"
	assert_status 0 "a legacy busy port from .env is not an error"
	assert_curl_contains "the .env ASSISTANT_HTTP_PORT is used" "127.0.0.1:9090/busy"
	assert_out_contains "the legacy .env deferral works" "audio owner is busy (reply); deferring $short"
}

test_explicit_empty_busy_url_disables_the_probe() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	WATCH_BUSY_URL=""
	: >"$SCENARIO/voice-running"
	printf '{"busy":true,"reasons":["music"]}\n' >"$SCENARIO/voice-busy-body"
	printf '{"busy":true,"reasons":["music"]}\n' >"$SCENARIO/busy-body"
	run_watch "$repo"
	assert_status 0 "an explicitly disabled busy probe deploys"
	[[ ! -s "$SCENARIO/exec-calls" ]] && pass || fail "a disabled probe never runs docker exec"
	assert_curl_not_contains "the legacy assistant is not probed" "127.0.0.1:8080/busy"
	assert_calls_contains "a disabled probe does not defer" "docker compose up -d --no-build --remove-orphans"
}

test_busy_deferral_is_capped() {
	local repo
	repo=$(new_repo)
	new_scenario
	# No settle window + 120 minute cap = 7200s; this commit is older.
	advance_origin "$repo" 8000
	printf '{"busy":true,"reasons":["music"]}\n' >"$SCENARIO/busy-body"
	run_watch "$repo"
	assert_status 0 "a capped deferral deploys"
	assert_out_contains "the cap is reported" "deploying"
	assert_out_contains "the cap warns" "after 120m of deferral"
	assert_calls_contains "past the cap the stack is restarted" "docker compose up -d --no-build --remove-orphans"
}

test_force_ignores_a_busy_assistant() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	printf '{"busy":true,"reasons":["reply"]}\n' >"$SCENARIO/busy-body"
	run_watch "$repo" --force
	assert_status 0 "force deploys a busy assistant"
	assert_calls_contains "force restarts the stack" "docker compose up -d --no-build --remove-orphans"
}

test_bad_max_defer_is_rejected() {
	local repo
	repo=$(new_repo)
	new_scenario
	OUT="$TMP/output.$$"
	(cd "$repo" && DEPLOY_WATCH_MAX_DEFER=soon DEPLOY_WATCH_LOCK="$SCENARIO/watch.lock" bash scripts/deploy-watch.sh) >"$OUT" 2>&1
	STATUS=$?
	assert_nonzero_status "a non-numeric cap is refused"
	assert_out_contains "the refusal says why" "DEPLOY_WATCH_MAX_DEFER must be a whole number"
}

test_force_ignores_settle_window() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 0
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	run_watch "$repo" --force
	assert_status 0 "forced young tip deploys"
	assert_calls_contains "forced young tip rebuilds the stack" "docker compose up -d --no-build --remove-orphans"
	assert_env_contains "forced young tip tags the new SHA" "GIT_SHA=$short"
}

test_future_commit_timestamp_is_clamped() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" -300
	WATCH_MIN_AGE=5
	run_watch "$repo"
	assert_status 0 "future-dated commit is not an error"
	assert_out_contains "future-dated commit is clamped to zero" "moved 0s ago"
	assert_out_contains "future-dated commit still waits" "waiting 300s for main to settle"
	assert_calls_empty "future-dated commit never reaches docker"
}

test_bad_settle_window_is_rejected() {
	local repo
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	WATCH_MIN_AGE=soon
	run_watch "$repo"
	assert_status 1 "non-numeric settle window is an error"
	assert_out_contains "non-numeric settle window says why" "DEPLOY_WATCH_MIN_AGE must be a whole number"
	assert_calls_empty "non-numeric settle window never reaches docker"
}

test_explicit_empty_process_port_uses_compose_default() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	printf 'CLANKA_VOICE_BUSY_PORT=9876\n' >"$repo/.env"
	WATCH_BUSY_URL="__UNSET__"
	WATCH_VOICE_PORT=""
	: >"$SCENARIO/voice-running"
	printf '{"busy":true,"reasons":["speaking"]}\n' >"$SCENARIO/voice-busy-body"
	run_watch "$repo"
	assert_status 0 "an explicitly empty process port uses Compose's default"
	if grep -qF 'http://127.0.0.1:8789/busy' "$SCENARIO/exec-calls"; then
		pass
	else
		fail "an explicitly empty CLANKA_VOICE_BUSY_PORT must fall back to 8789, not .env 9876"
	fi
	assert_out_contains "the deferral names the reason" "audio owner is busy (speaking); deferring $short"
}

test_running_voice_container_env_addr_wins() {
	local repo short
	repo=$(new_repo)
	new_scenario
	advance_origin "$repo" 1200
	short="$(git -C "$repo" rev-parse --short "$NEW_SHA")"
	printf 'CLANKA_VOICE_BUSY_PORT=9876\n' >"$repo/.env"
	WATCH_BUSY_URL="__UNSET__"
	: >"$SCENARIO/voice-running"
	printf 'VOICE_BUSY_ADDR=127.0.0.1:9444\n' >"$SCENARIO/voice-env"
	printf '{"busy":true,"reasons":["listening"]}\n' >"$SCENARIO/voice-busy-body"
	run_watch "$repo"
	assert_status 0 "container VOICE_BUSY_ADDR is probed without error"
	if grep -qF 'http://127.0.0.1:9444/busy' "$SCENARIO/exec-calls"; then
		pass
	else
		fail "running container VOICE_BUSY_ADDR must be preferred over .env"
	fi
	assert_out_contains "the container-addr deferral names the reason" "audio owner is busy (listening); deferring $short"
}

run_test() {
	local name=$1
	printf '== %s\n' "$name"
	"$name"
}

run_test test_help
run_test test_unknown_flag
run_test test_no_new_commit
run_test test_ci_green_deploys
run_test test_ci_failed_deploy_is_reported
run_test test_deploys_the_ci_checked_sha_even_if_origin_advances
run_test test_ci_pending_waits
run_test test_ci_red_does_not_deploy
run_test test_ci_disabled_deploys
run_test test_ci_unreachable_still_deploys
run_test test_ci_malformed_payload_still_deploys
run_test test_no_ci_checks_warns_and_deploys
run_test test_dirty_tree_is_left_alone
run_test test_non_main_branch_is_left_alone
run_test test_branch_without_upstream_is_left_alone
run_test test_local_commit_ahead_is_left_alone
run_test test_diverged_history_is_left_alone
run_test test_success_without_a_deployed_record_is_an_error
run_test test_detached_rollback_recovers_when_origin_moves
run_test test_dry_run_changes_nothing
run_test test_lock_held_skips
run_test test_force_deploys_when_current
run_test test_young_tip_waits_for_settle
run_test test_settled_tip_deploys
run_test test_settle_window_can_be_disabled
run_test test_fresh_tip_deploys_by_default
run_test test_busy_assistant_defers_the_deploy
run_test test_idle_assistant_deploys
run_test test_voice_busy_probe_defers_by_default
run_test test_idle_voice_probe_deploys_without_legacy_probe
run_test test_voice_probe_unreachable_falls_back_to_assistant
run_test test_both_busy_probes_unreachable_deploys
run_test test_voice_busy_port_can_be_overridden
run_test test_voice_busy_port_is_read_from_the_env_file
run_test test_process_environment_port_wins_over_the_env_file
run_test test_explicit_empty_process_port_uses_compose_default
run_test test_running_voice_container_env_addr_wins
run_test test_legacy_busy_port_is_read_from_the_env_file
run_test test_explicit_empty_busy_url_disables_the_probe
run_test test_busy_deferral_is_capped
run_test test_force_ignores_a_busy_assistant
run_test test_bad_max_defer_is_rejected
run_test test_force_ignores_settle_window
run_test test_future_commit_timestamp_is_clamped
run_test test_bad_settle_window_is_rejected

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]
