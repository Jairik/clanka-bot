#!/usr/bin/env bash
# Post-deploy smoke check for the Hermes core and (when configured) the stock
# Webapp. It proves the API is reachable, fails closed without its bearer, and
# answers a model listing with the configured key. No model call is made and
# the key is never printed.
#
#   scripts/smoke.sh
#
# Environment (a value in the environment wins over the env file):
#   CLANKA_CORE_API_KEY         required bearer for the core API
#   CLANKA_CORE_API_PORT        loopback API port (default 8642)
#   CLANKA_CORE_WEBAPP_PORT     loopback Webapp port (default 9120)
#   CLANKA_CORE_WEBAPP_USERNAME Webapp sign-in user (auth triad)
#   CLANKA_CORE_WEBAPP_PASSWORD Webapp sign-in password (auth triad)
#   CLANKA_CORE_WEBAPP_SECRET   stable Webapp session secret (auth triad)
#   SMOKE_REQUIRE_WEBAPP       1 makes the Webapp check mandatory
#   SMOKE_CORE_URL              full API base URL override
#   SMOKE_WEBAPP_URL            full Webapp base URL override
#   SMOKE_TIMEOUT               curl max-time in seconds (default 10)
#   SMOKE_ENV_FILE              path to the env file (default $ROOT/.env)
#
# The bearer is passed through a temporary mode-0600 header file, never on the
# command line, so it cannot appear in process listings or logs.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ENV_FILE="${SMOKE_ENV_FILE:-$ROOT/.env}"

# Read one value from the env file using Compose-compatible quote and inline
# comment rules, without echoing it. A value already exported wins.
env_file_value() {
	local key=$1
	[[ -f "$ENV_FILE" ]] || return 0
	if command -v python3 >/dev/null 2>&1; then
		python3 -I - "$ENV_FILE" "$key" <<'PY' 2>/dev/null || true
import re
import sys

path, target = sys.argv[1], sys.argv[2]
found = ""
key_re = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
with open(path, "r", encoding="utf-8", errors="replace") as f:
    for raw in f:
        line = raw.rstrip("\r\n")
        m = key_re.match(line)
        if not m or m.group(1) != target:
            continue
        val = m.group(2).lstrip()
        if not val:
            found = ""
            continue
        if val[0] in ("'", '"'):
            quote = val[0]
            out = []
            escaped = False
            closed = False
            for ch in val[1:]:
                if quote == '"' and escaped:
                    out.append(ch)
                    escaped = False
                elif quote == '"' and ch == "\\":
                    escaped = True
                elif ch == quote:
                    closed = True
                    break
                else:
                    out.append(ch)
            found = "".join(out) if closed else val.rstrip()
        else:
            # Strip trailing inline comment preceded by whitespace.
            out = []
            for idx, ch in enumerate(val):
                if ch == "#" and (idx == 0 or val[idx - 1].isspace()):
                    break
                out.append(ch)
            found = "".join(out).rstrip()
sys.stdout.write(found)
PY
		return 0
	fi
	local line
	line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$ENV_FILE" 2>/dev/null | tail -n 1 || true)"
	[[ -n "$line" ]] || return 0
	line="${line#*=}"
	line="${line%$'\r'}"
	line="${line%%[[:space:]]#*}"
	if [[ ${#line} -ge 2 ]]; then
		case "${line:0:1}${line: -1}" in
		'""' | "''") line="${line:1:${#line}-2}" ;;
		esac
	fi
	printf '%s' "$line"
}

value() {
	local key=$1 fallback=${2:-} current="${!1:-}"
	if [[ -n "$current" ]]; then
		printf '%s' "$current"
		return 0
	fi
	current="$(env_file_value "$key")"
	if [[ -n "$current" ]]; then
		printf '%s' "$current"
	else
		printf '%s' "$fallback"
	fi
}

die() {
	printf 'smoke: error: %s\n' "$*" >&2
	exit 1
}

api_key="$(value CLANKA_CORE_API_KEY)"
if [[ -z "$api_key" ]]; then
	die "CLANKA_CORE_API_KEY is empty; set it in the environment or $ENV_FILE (the key is required and is never printed)"
fi

api_port="$(value CLANKA_CORE_API_PORT 8642)"
webapp_port="$(value CLANKA_CORE_WEBAPP_PORT 9120)"
timeout="${SMOKE_TIMEOUT:-10}"

core_url="${SMOKE_CORE_URL:-http://127.0.0.1:${api_port}}"
webapp_url="${SMOKE_WEBAPP_URL:-http://127.0.0.1:${webapp_port}}"
core_url="${core_url%/}"
webapp_url="${webapp_url%/}"

webapp_user="$(value CLANKA_CORE_WEBAPP_USERNAME)"
webapp_password="$(value CLANKA_CORE_WEBAPP_PASSWORD)"
webapp_secret="$(value CLANKA_CORE_WEBAPP_SECRET)"
webapp_configured=0
if [[ -n "$webapp_user" && -n "$webapp_password" && -n "$webapp_secret" ]]; then
	webapp_configured=1
fi
require_webapp="${SMOKE_REQUIRE_WEBAPP:-0}"

if [[ "$require_webapp" == "1" && "$webapp_configured" -ne 1 ]]; then
	missing=()
	for key in CLANKA_CORE_WEBAPP_USERNAME CLANKA_CORE_WEBAPP_PASSWORD CLANKA_CORE_WEBAPP_SECRET; do
		[[ -n "$(value "$key")" ]] || missing+=("$key")
	done
	die "SMOKE_REQUIRE_WEBAPP=1 but the Webapp auth triad is incomplete: missing ${missing[*]}"
fi

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/smoke.XXXXXX")"
HEADER_FILE="$TMP_DIR/authorization"
BODY_FILE="$TMP_DIR/body"
ERR_FILE="$TMP_DIR/error"
cleanup() {
	rm -rf "$TMP_DIR"
}
trap cleanup EXIT
printf 'Authorization: Bearer %s\n' "$api_key" >"$HEADER_FILE"
chmod 600 "$HEADER_FILE"

HTTP_CODE=""
CURL_ERROR=""

# http_get URL OUTFILE [extra curl args...]
http_get() {
	local url=$1 out=$2
	shift 2
	: >"$out"
	: >"$ERR_FILE"
	if ! HTTP_CODE="$(curl -sS -o "$out" -w '%{http_code}' --max-time "$timeout" "$@" "$url" 2>"$ERR_FILE")"; then
		CURL_ERROR="$(head -n 1 "$ERR_FILE" 2>/dev/null || true)"
		return 1
	fi
	return 0
}

# 1. Health.
if ! http_get "$core_url/health" "$BODY_FILE"; then
	die "request to $core_url/health failed: ${CURL_ERROR:-network error}"
fi
[[ "$HTTP_CODE" == "200" ]] || die "GET $core_url/health returned HTTP $HTTP_CODE, want 200"
printf 'smoke: ok core health (%s/health)\n' "$core_url"

# 2. The API must reject model discovery without a bearer.
if ! http_get "$core_url/v1/models" "$BODY_FILE"; then
	die "request to $core_url/v1/models without a bearer failed: ${CURL_ERROR:-network error}"
fi
[[ "$HTTP_CODE" == "401" ]] ||
	die "GET $core_url/v1/models without a bearer returned HTTP $HTTP_CODE, want 401 (auth is not fail-closed)"
printf 'smoke: ok api auth is fail-closed (401 without bearer)\n'

# 3. The configured bearer must return a real, non-empty model list.
if ! http_get "$core_url/v1/models" "$BODY_FILE" -H "@$HEADER_FILE"; then
	die "authenticated request to $core_url/v1/models failed: ${CURL_ERROR:-network error}"
fi
[[ "$HTTP_CODE" == "200" ]] || die "GET $core_url/v1/models with the bearer returned HTTP $HTTP_CODE, want 200"
command -v python3 >/dev/null 2>&1 || die "python3 is required to validate the models response"

model_count="$(python3 -I - "$BODY_FILE" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        data = json.load(f)
except Exception as e:
    sys.stderr.write(f"smoke: invalid JSON model list: {e}\n")
    sys.exit(1)

models = data.get("data") if isinstance(data, dict) else None
if not isinstance(models, list) or not models:
    sys.stderr.write("smoke: /v1/models returned no data list\n")
    sys.exit(1)
print(len(models))
PY
)" || die "GET $core_url/v1/models did not return a valid non-empty data list"
printf 'smoke: ok api models (%s model(s) with bearer)\n' "$model_count"

# 4. The Webapp sign-in surface when configured (or explicitly required).
if [[ "$webapp_configured" -eq 1 ]]; then
	if ! http_get "$webapp_url/api/status" "$BODY_FILE"; then
		die "request to $webapp_url/api/status failed: ${CURL_ERROR:-network error}"
	fi
	[[ "$HTTP_CODE" == "200" ]] || die "GET $webapp_url/api/status returned HTTP $HTTP_CODE, want 200"
	python3 -I - "$BODY_FILE" <<'PY' || die "Webapp auth status is not fail-closed"
import json
import sys

try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        status = json.load(f)
except Exception as e:
    sys.stderr.write(f"smoke: invalid Webapp status JSON: {e}\n")
    sys.exit(1)

if not isinstance(status, dict):
    sys.stderr.write("smoke: Webapp status is not an object\n")
    sys.exit(1)
if status.get("auth_required") is not True:
    sys.stderr.write("smoke: Webapp did not report auth_required=true\n")
    sys.exit(1)
providers = status.get("auth_providers")
if not isinstance(providers, list) or "basic" not in providers:
    sys.stderr.write('smoke: Webapp did not report the "basic" auth provider\n')
    sys.exit(1)
PY
	printf 'smoke: ok webapp auth (auth_required=true, basic)\n'
elif [[ "$require_webapp" == "1" ]]; then
	die "SMOKE_REQUIRE_WEBAPP=1 but the Webapp auth triad is not configured"
else
	printf 'smoke: note: Webapp auth triad is not configured; skipping the Webapp check (set SMOKE_REQUIRE_WEBAPP=1 to require it)\n'
fi

printf 'smoke: ok\n'
