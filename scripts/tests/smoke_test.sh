#!/usr/bin/env bash
# Black-box tests for scripts/smoke.sh.
#
# Stubs curl on PATH and exercises the Hermes core smoke branches:
#   - a missing API key fails without making a request
#   - an empty legacy dashboard owner does NOT skip the check
#   - a healthy core passes with the key read from the env file or environment
#   - non-200 health, a 200 without a bearer, a failed authenticated listing,
#     invalid JSON and an empty model list all fail
#   - the Webapp check runs when its auth triad is configured, skips with a
#     note otherwise, and can be made mandatory with SMOKE_REQUIRE_WEBAPP
#   - URL overrides and SMOKE_TIMEOUT reach curl
#   - the key is never printed or placed on the curl command line
set -uo pipefail

TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TESTS_DIR/../.." && pwd)"
SMOKE_SRC="$REPO_ROOT/scripts/smoke.sh"

TMP_BASE="${TMPDIR:-/tmp/opencode}"
mkdir -p "$TMP_BASE"
TMP="$(mktemp -d "$TMP_BASE/smoke-test.XXXXXX")"
STUB_BIN="$TMP/bin"
mkdir -p "$STUB_BIN"
trap 'rm -rf "$TMP"' EXIT

PASS=0
FAIL=0
STATUS=0
OUT=""
SCENARIO=""
SECRET="smoke-secret-api-key-0123456789"

pass() { PASS=$((PASS + 1)); }

fail() {
	FAIL=$((FAIL + 1))
	printf 'FAIL: %s\n' "$*"
	if [[ -f "$OUT" ]]; then
		printf -- '--- output ---\n'
		cat "$OUT"
		printf -- '--------------\n'
	fi
}

assert_status() {
	local want=$1 desc=$2
	if [[ "$STATUS" == "$want" ]]; then pass; else fail "$desc: exit $STATUS, want $want"; fi
}

assert_nonzero() {
	local desc=$1
	if [[ "$STATUS" -ne 0 ]]; then pass; else fail "$desc: exit $STATUS, expected non-zero"; fi
}

assert_out_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$OUT"; then pass; else fail "$desc: output lacks '$needle'"; fi
}

assert_out_not_contains() {
	local desc=$1 needle=$2
	if ! grep -qF -- "$needle" "$OUT"; then pass; else fail "$desc: output unexpectedly contains '$needle'"; fi
}

assert_calls_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$SCENARIO/curl_args"; then pass; else fail "$desc: curl calls lack '$needle'"; fi
}

assert_calls_empty() {
	local desc=$1
	if [[ ! -s "$SCENARIO/curl_args" ]]; then pass; else fail "$desc: curl was called: $(tr '\n' ';' <"$SCENARIO/curl_args")"; fi
}

write_curl_stub() {
	cat >"$STUB_BIN/curl" <<'STUB'
#!/usr/bin/env bash
set -uo pipefail
dir="${STUB_DIR:?STUB_DIR is required}"
printf '%s\n' "$*" >>"$dir/curl_args"

if [[ -f "$dir/curl_exit" ]]; then
	echo "curl: (7) Failed to connect" >&2
	exit "$(cat "$dir/curl_exit")"
fi

url="${!#}"
out_file=""
authorized=0
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
	if [[ "${args[i]}" == "-o" && $((i + 1)) -lt ${#args[@]} ]]; then
		out_file="${args[i + 1]}"
	fi
	if [[ "${args[i]}" == "-H" && $((i + 1)) -lt ${#args[@]} ]]; then
		header="${args[i + 1]}"
		if [[ "$header" == @* ]]; then
			header="$(cat "${header#@}" 2>/dev/null || true)"
		fi
		[[ "$header" == "Authorization: Bearer "* ]] && authorized=1
	fi
done

code=200
body=""
case "$url" in
*/health)
	[[ -f "$dir/health_code" ]] && code="$(cat "$dir/health_code")"
	[[ -f "$dir/health_body" ]] && body="$(cat "$dir/health_body")"
	;;
*/v1/models)
	if [[ "$authorized" -eq 1 ]]; then
		[[ -f "$dir/models_auth_code" ]] && code="$(cat "$dir/models_auth_code")"
		[[ -f "$dir/models_auth_body" ]] && body="$(cat "$dir/models_auth_body")"
	else
		[[ -f "$dir/models_code" ]] && code="$(cat "$dir/models_code")"
		[[ -f "$dir/models_body" ]] && body="$(cat "$dir/models_body")"
	fi
	;;
*/api/status)
	[[ -f "$dir/webapp_code" ]] && code="$(cat "$dir/webapp_code")"
	[[ -f "$dir/webapp_body" ]] && body="$(cat "$dir/webapp_body")"
	;;
*)
	[[ -f "$dir/unknown_code" ]] && code="$(cat "$dir/unknown_code")"
	;;
esac

if [[ -n "$out_file" ]]; then
	printf '%s' "$body" >"$out_file"
fi
printf '%s' "$code"
STUB
	chmod +x "$STUB_BIN/curl"
}

write_curl_stub

new_scenario() {
	SCENARIO="$(mktemp -d "$TMP/scenario.XXXXXX")"
	: >"$SCENARIO/curl_args"
	cat >"$SCENARIO/.env" <<EOF
CLANKA_CORE_API_KEY=$SECRET
EOF
	echo 200 >"$SCENARIO/health_code"
	echo '{"status":"ok"}' >"$SCENARIO/health_body"
	echo 401 >"$SCENARIO/models_code"
	echo '{"error":"unauthorized"}' >"$SCENARIO/models_body"
	echo 200 >"$SCENARIO/models_auth_code"
	echo '{"object":"list","data":[{"id":"hermes-agent"}]}' >"$SCENARIO/models_auth_body"
	echo 200 >"$SCENARIO/webapp_code"
	echo '{"auth_required":true,"auth_providers":["basic"]}' >"$SCENARIO/webapp_body"
}

run_smoke() {
	local env_file=$1
	shift
	OUT="$(mktemp "$TMP/out.XXXXXX")"
	STATUS=0
	(
		unset CLANKA_CORE_API_KEY CLANKA_CORE_API_PORT CLANKA_CORE_WEBAPP_PORT \
			CLANKA_CORE_WEBAPP_USERNAME CLANKA_CORE_WEBAPP_PASSWORD \
			CLANKA_CORE_WEBAPP_SECRET SMOKE_CORE_URL SMOKE_WEBAPP_URL \
			SMOKE_REQUIRE_WEBAPP SMOKE_TIMEOUT 2>/dev/null || true
		export PATH="$STUB_BIN:$PATH"
		export STUB_DIR="$SCENARIO"
		export SMOKE_ENV_FILE="$env_file"
		env "$@" "$SMOKE_SRC"
	) >"$OUT" 2>&1 || STATUS=$?
}

set_webapp_triad() {
	cat >>"$SCENARIO/.env" <<'EOF'
CLANKA_CORE_WEBAPP_USERNAME=owner
CLANKA_CORE_WEBAPP_PASSWORD=synthetic-password
CLANKA_CORE_WEBAPP_SECRET=synthetic-session-secret
EOF
}

test_missing_key_fails() {
	new_scenario
	: >"$SCENARIO/.env"
	run_smoke "$SCENARIO/.env"
	assert_nonzero "missing API key fails"
	assert_out_contains "missing key is named" "CLANKA_CORE_API_KEY is empty"
	assert_out_contains "missing key explains the env file" "$SCENARIO/.env"
	assert_calls_empty "missing key never calls curl"
}

test_empty_legacy_owner_does_not_skip() {
	new_scenario
	cat >"$SCENARIO/.env" <<EOF
ASSISTANT_DASHBOARD_OWNER=
CLANKA_CORE_API_KEY=$SECRET
EOF
	run_smoke "$SCENARIO/.env"
	assert_status 0 "empty legacy owner still runs the Hermes smoke"
	assert_out_contains "smoke passes" "smoke: ok"
	assert_out_not_contains "empty owner never skips the smoke turn" "ASSISTANT_DASHBOARD_OWNER is empty"
	assert_out_not_contains "empty owner never says the turn is skipped" "skipping smoke turn"
	assert_calls_contains "health was checked" "/health"
}

test_success_from_env_file() {
	new_scenario
	cat >"$SCENARIO/.env" <<EOF
CLANKA_CORE_API_KEY=$SECRET
CLANKA_CORE_API_PORT=18642
CLANKA_CORE_WEBAPP_PORT=19120
CLANKA_CORE_WEBAPP_USERNAME=owner
CLANKA_CORE_WEBAPP_PASSWORD=synthetic-password
CLANKA_CORE_WEBAPP_SECRET=synthetic-session-secret
EOF
	run_smoke "$SCENARIO/.env"
	assert_status 0 "env-file smoke passes"
	assert_out_contains "health passes" "smoke: ok core health"
	assert_out_contains "auth is fail-closed" "smoke: ok api auth is fail-closed"
	assert_out_contains "models pass" "smoke: ok api models (1 model(s) with bearer)"
	assert_calls_contains "API port comes from the env file" "127.0.0.1:18642/health"
	assert_calls_contains "Webapp port comes from the env file" "127.0.0.1:19120/api/status"
	assert_out_not_contains "key is not printed" "$SECRET"
	if grep -qF -- "$SECRET" "$SCENARIO/curl_args"; then
		fail "key appeared on the curl command line"
	else
		pass
	fi
}

test_success_from_environment() {
	new_scenario
	: >"$SCENARIO/.env"
	run_smoke "$SCENARIO/.env" \
		CLANKA_CORE_API_KEY="$SECRET" \
		CLANKA_CORE_API_PORT=18643 \
		CLANKA_CORE_WEBAPP_PORT=19121 \
		CLANKA_CORE_WEBAPP_USERNAME=owner \
		CLANKA_CORE_WEBAPP_PASSWORD=synthetic-password \
		CLANKA_CORE_WEBAPP_SECRET=synthetic-session-secret
	assert_status 0 "environment smoke passes"
	assert_calls_contains "API port comes from the environment" "127.0.0.1:18643/health"
	assert_calls_contains "Webapp port comes from the environment" "127.0.0.1:19121/api/status"
}

test_process_environment_wins_over_env_file() {
	new_scenario
	cat >"$SCENARIO/.env" <<EOF
CLANKA_CORE_API_KEY=$SECRET
CLANKA_CORE_API_PORT=18647
CLANKA_CORE_WEBAPP_PORT=19122
CLANKA_CORE_WEBAPP_USERNAME=owner
CLANKA_CORE_WEBAPP_PASSWORD=synthetic-password
CLANKA_CORE_WEBAPP_SECRET=synthetic-session-secret
EOF
	# Compose lets an exported value win over the same key in .env; the smoke
	# ports must resolve the same way or it probes a host the deploy never used.
	run_smoke "$SCENARIO/.env" \
		CLANKA_CORE_API_PORT=18648 \
		CLANKA_CORE_WEBAPP_PORT=19123
	assert_status 0 "an exported port wins over the env file"
	assert_calls_contains "the process API port wins" "127.0.0.1:18648/health"
	assert_calls_contains "the process Webapp port wins" "127.0.0.1:19123/api/status"
}

test_health_non_200_fails() {
	new_scenario
	echo 503 >"$SCENARIO/health_code"
	run_smoke "$SCENARIO/.env"
	assert_nonzero "non-200 health fails"
	assert_out_contains "health status is reported" "health returned HTTP 503"
}

test_unauthenticated_models_200_fails() {
	new_scenario
	echo 200 >"$SCENARIO/models_code"
	run_smoke "$SCENARIO/.env"
	assert_nonzero "unauthenticated 200 fails"
	assert_out_contains "the fail-closed rule is named" "auth is not fail-closed"
}

test_authenticated_models_non_200_fails() {
	new_scenario
	echo 403 >"$SCENARIO/models_auth_code"
	run_smoke "$SCENARIO/.env"
	assert_nonzero "failed authenticated listing fails"
	assert_out_contains "authenticated status is reported" "with the bearer returned HTTP 403"
}

test_authenticated_models_invalid_json_fails() {
	new_scenario
	echo 'not json at all' >"$SCENARIO/models_auth_body"
	run_smoke "$SCENARIO/.env"
	assert_nonzero "invalid model JSON fails"
	assert_out_contains "invalid JSON is reported" "did not return a valid non-empty data list"
}

test_authenticated_models_empty_data_fails() {
	new_scenario
	echo '{"object":"list","data":[]}' >"$SCENARIO/models_auth_body"
	run_smoke "$SCENARIO/.env"
	assert_nonzero "empty model list fails"
	assert_out_contains "empty list is reported" "did not return a valid non-empty data list"
}

test_webapp_configured_success() {
	new_scenario
	set_webapp_triad
	run_smoke "$SCENARIO/.env"
	assert_status 0 "configured Webapp passes"
	assert_out_contains "Webapp auth is reported" "smoke: ok webapp auth (auth_required=true, basic)"
	assert_calls_contains "Webapp status was checked" "/api/status"
}

test_webapp_unconfigured_skips_with_note() {
	new_scenario
	run_smoke "$SCENARIO/.env"
	assert_status 0 "unconfigured Webapp skips without failing"
	assert_out_contains "the skip is explicit" "skipping the Webapp check"
	assert_out_not_contains "the Webapp check did not run" "smoke: ok webapp auth"
	if grep -qF -- "/api/status" "$SCENARIO/curl_args"; then
		fail "Webapp status was called without a configured triad"
	else
		pass
	fi
}

test_webapp_required_without_triad_fails() {
	new_scenario
	run_smoke "$SCENARIO/.env" SMOKE_REQUIRE_WEBAPP=1
	assert_nonzero "required Webapp without a triad fails"
	assert_out_contains "the missing triad is named" "Webapp auth triad is incomplete"
	assert_out_contains "the missing keys are named" "CLANKA_CORE_WEBAPP_PASSWORD"
}

test_webapp_auth_not_required_fails() {
	new_scenario
	set_webapp_triad
	echo '{"auth_required":false,"auth_providers":["basic"]}' >"$SCENARIO/webapp_body"
	run_smoke "$SCENARIO/.env"
	assert_nonzero "auth_required=false fails"
	assert_out_contains "the auth_required failure is named" "auth_required=true"
}

test_webapp_basic_provider_missing_fails() {
	new_scenario
	set_webapp_triad
	echo '{"auth_required":true,"auth_providers":["oauth"]}' >"$SCENARIO/webapp_body"
	run_smoke "$SCENARIO/.env"
	assert_nonzero "missing basic provider fails"
	assert_out_contains "the basic provider failure is named" 'basic'
}

test_webapp_non_200_fails() {
	new_scenario
	set_webapp_triad
	echo 502 >"$SCENARIO/webapp_code"
	run_smoke "$SCENARIO/.env"
	assert_nonzero "non-200 Webapp status fails"
	assert_out_contains "Webapp status is reported" "api/status returned HTTP 502"
}

test_url_overrides() {
	new_scenario
	set_webapp_triad
	run_smoke "$SCENARIO/.env" \
		SMOKE_CORE_URL="http://127.0.0.1:19999/" \
		SMOKE_WEBAPP_URL="http://127.0.0.1:19998/"
	assert_status 0 "URL overrides pass"
	assert_calls_contains "core URL override is used" "http://127.0.0.1:19999/health"
	assert_calls_contains "Webapp URL override is used" "http://127.0.0.1:19998/api/status"
}

test_timeout_is_passed() {
	new_scenario
	run_smoke "$SCENARIO/.env" SMOKE_TIMEOUT=3
	assert_status 0 "custom timeout passes"
	assert_calls_contains "timeout reaches curl" "--max-time 3"
}

test_network_failure_fails() {
	new_scenario
	echo 7 >"$SCENARIO/curl_exit"
	run_smoke "$SCENARIO/.env"
	assert_nonzero "network failure fails"
	assert_out_contains "network failure is reported" "failed"
}

test_quoted_env_values_are_read() {
	new_scenario
	cat >"$SCENARIO/.env" <<EOF
CLANKA_CORE_API_KEY="$SECRET" # operator inline comment
CLANKA_CORE_WEBAPP_USERNAME="owner" # comment
CLANKA_CORE_WEBAPP_PASSWORD="synthetic#password with spaces" # trailing comment
CLANKA_CORE_WEBAPP_SECRET='synthetic-secret' # single quoted
EOF
	run_smoke "$SCENARIO/.env"
	assert_status 0 "quoted env values with inline comments pass"
	assert_out_contains "Webapp was checked" "smoke: ok webapp auth"
	assert_out_not_contains "secret never leaks" "$SECRET"
}

test_env_file_values_expand_earlier_keys() {
	new_scenario
	cat >"$SCENARIO/.env" <<EOF
CLANKA_CORE_API_KEY=$SECRET
SMOKE_BASE_PORT=18645
CLANKA_CORE_API_PORT=\${SMOKE_BASE_PORT}
CLANKA_CORE_WEBAPP_PORT=\$SMOKE_BASE_PORT
CLANKA_CORE_WEBAPP_USERNAME=owner
CLANKA_CORE_WEBAPP_PASSWORD=synthetic-password
CLANKA_CORE_WEBAPP_SECRET=synthetic-session-secret
EOF
	run_smoke "$SCENARIO/.env"
	assert_status 0 "interpolated env values pass"
	assert_calls_contains "braced reference expands an earlier .env key" "127.0.0.1:18645/health"
	assert_calls_contains "bare reference expands an earlier .env key" "127.0.0.1:18645/api/status"
	assert_out_not_contains "secret never leaks" "$SECRET"
}

test_env_file_values_expand_process_environment() {
	new_scenario
	cat >"$SCENARIO/.env" <<'EOF'
CLANKA_CORE_API_KEY=placeholder
CLANKA_CORE_API_PORT=${SMOKE_PROCESS_PORT}
CLANKA_CORE_WEBAPP_PORT=${SMOKE_PROCESS_PORT}
EOF
	# The key is supplied by the process environment, which wins over .env;
	# the ports only exist as references in the file.
	run_smoke "$SCENARIO/.env" \
		CLANKA_CORE_API_KEY="$SECRET" \
		SMOKE_PROCESS_PORT=18646
	assert_status 0 "process-environment interpolation passes"
	assert_calls_contains "the process environment expands in .env" "127.0.0.1:18646/health"
	assert_out_not_contains "secret never leaks" "$SECRET"
}

run_test() {
	local name=$1
	printf '== %s\n' "$name"
	"$name"
}

run_test test_missing_key_fails
run_test test_empty_legacy_owner_does_not_skip
run_test test_success_from_env_file
run_test test_success_from_environment
run_test test_process_environment_wins_over_env_file
run_test test_health_non_200_fails
run_test test_unauthenticated_models_200_fails
run_test test_authenticated_models_non_200_fails
run_test test_authenticated_models_invalid_json_fails
run_test test_authenticated_models_empty_data_fails
run_test test_webapp_configured_success
run_test test_webapp_unconfigured_skips_with_note
run_test test_webapp_required_without_triad_fails
run_test test_webapp_auth_not_required_fails
run_test test_webapp_basic_provider_missing_fails
run_test test_webapp_non_200_fails
run_test test_url_overrides
run_test test_timeout_is_passed
run_test test_network_failure_fails
run_test test_quoted_env_values_are_read
run_test test_env_file_values_expand_earlier_keys
run_test test_env_file_values_expand_process_environment

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]
