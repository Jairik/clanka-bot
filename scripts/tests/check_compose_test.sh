#!/usr/bin/env bash
# Black-box tests for scripts/check-compose.sh.
#
# Each fixture is a tiny repo-shaped directory (`docker-compose.yml` plus
# optional service Dockerfiles) with the checker copied in, so the tests cover
# the conventions other tickets must follow: image tags, restarts, local-only
# health checks, the least-privilege block and the ML weights layer that must
# precede code COPYs. One test runs the checker against the real compose file.
set -uo pipefail

TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TESTS_DIR/../.." && pwd)"
CHECK_SRC="$REPO_ROOT/scripts/check-compose.sh"

TMP_BASE="${TMPDIR:-/tmp/opencode}"
mkdir -p "$TMP_BASE"
TMP="$(mktemp -d "$TMP_BASE/check-compose-test.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

PASS=0
FAIL=0
STATUS=0
OUT=""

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

new_fixture() {
	FIXTURE="$(mktemp -d "$TMP/fixture.XXXXXX")"
	mkdir -p "$FIXTURE/scripts"
	cp "$CHECK_SRC" "$FIXTURE/scripts/check-compose.sh"
	chmod +x "$FIXTURE/scripts/check-compose.sh"
}

write_valid_assistant_compose() {
	mkdir -p "$FIXTURE/assistant"
	printf 'FROM scratch\n' >"$FIXTURE/assistant/Dockerfile"
	cat >"$FIXTURE/docker-compose.yml" <<'YAML'
services:
  assistant:
    build: ./assistant
    image: clanka/assistant:${CLANKA_TAG_ASSISTANT:-${GIT_SHA:-dev}}
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    pids_limit: 256
    healthcheck:
      test: ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/healthz"]
      interval: 10s
YAML
}

# The two services the privilege convention exempts on purpose.
write_privilege_exception_services() {
	mkdir -p "$FIXTURE/soloist" "$FIXTURE/dashboard"
	printf 'FROM scratch\n' >"$FIXTURE/soloist/Dockerfile"
	printf 'FROM scratch\n' >"$FIXTURE/dashboard/Dockerfile"
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
  soloist:
    build: ./soloist
    image: clanka/soloist:${CLANKA_TAG_SOLOIST:-${GIT_SHA:-dev}}
    restart: unless-stopped
    network_mode: host
    security_opt:
      - no-new-privileges:true
    healthcheck:
      test: ["CMD", "/usr/local/bin/healthcheck.sh"]
      interval: 10s
  dashboard-web:
    build: ./dashboard
    image: clanka/dashboard-web:${CLANKA_TAG_DASHBOARD_WEB:-${GIT_SHA:-dev}}
    restart: unless-stopped
    healthcheck:
      test: ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/healthz"]
      interval: 10s
YAML
}

run_check() {
	OUT="$TMP/output.$$"
	(cd "$FIXTURE" && bash scripts/check-compose.sh) >"$OUT" 2>&1
	STATUS=$?
}

assert_status() {
	local want=$1 desc=$2
	if [[ "$STATUS" == "$want" ]]; then pass; else fail "$desc: exit $STATUS, want $want"; fi
}

assert_out_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$OUT"; then pass; else fail "$desc: output lacks '$needle'"; fi
}

test_accepts_the_current_conventions() {
	new_fixture
	write_valid_assistant_compose
	run_check
	assert_status 0 "valid compose passes"
	assert_out_contains "checker reports success" "OK"
}

test_requires_sha_image_tag() {
	new_fixture
	write_valid_assistant_compose
	sed -i 's|clanka/assistant:${CLANKA_TAG_ASSISTANT:-${GIT_SHA:-dev}}|clanka/assistant:latest|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "non-SHA image tag fails"
	assert_out_contains "image failure is named" "image must be clanka/assistant"
}

test_requires_restart_policy() {
	new_fixture
	write_valid_assistant_compose
	sed -i '/restart: unless-stopped/d' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "missing restart policy fails"
	assert_out_contains "restart failure is named" "restart"
}

test_requires_healthcheck() {
	new_fixture
	write_valid_assistant_compose
	sed -i '/healthcheck:/,+2d' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "missing healthcheck fails"
	assert_out_contains "healthcheck failure is named" "healthcheck"
}

test_rejects_internet_healthcheck() {
	new_fixture
	write_valid_assistant_compose
	sed -i 's|http://127.0.0.1:8080/healthz|https://example.com/health|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "internet healthcheck fails"
	assert_out_contains "external host is named" "example.com"
}

write_tts_service() {
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
  tts:
    build:
      context: ./tts
    image: clanka/tts:${CLANKA_TAG_TTS:-${GIT_SHA:-dev}}
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    pids_limit: 256
    healthcheck:
      test: ["CMD", "python", "-c", "import socket; socket.create_connection(('127.0.0.1', 10200), 1)"]
YAML
}

test_accepts_weights_before_code_copy() {
	new_fixture
	write_valid_assistant_compose
	write_tts_service
	mkdir -p "$FIXTURE/tts"
	cat >"$FIXTURE/tts/Dockerfile" <<'DOCKER'
FROM python:3.12-slim
COPY requirements.txt /app/
RUN pip install -r /app/requirements.txt
RUN python -c "from huggingface_hub import snapshot_download; snapshot_download('kyutai/pocket-tts', local_dir='/models/tts')"
COPY app /app
DOCKER
	run_check
	assert_status 0 "weights before code passes"
	assert_out_contains "checker reports success" "OK"
}

test_rejects_code_copy_before_weights() {
	new_fixture
	write_valid_assistant_compose
	write_tts_service
	mkdir -p "$FIXTURE/tts"
	cat >"$FIXTURE/tts/Dockerfile" <<'DOCKER'
FROM python:3.12-slim
COPY app /app
RUN python -c "from huggingface_hub import snapshot_download; snapshot_download('kyutai/pocket-tts', local_dir='/models/tts')"
DOCKER
	run_check
	assert_status 1 "code before weights fails"
	assert_out_contains "weights ordering failure is named" "weights"
}

test_accepts_prefetch_script_weights_layer() {
	new_fixture
	write_valid_assistant_compose
	write_tts_service
	mkdir -p "$FIXTURE/tts"
	cat >"$FIXTURE/tts/Dockerfile" <<'DOCKER'
FROM python:3.12-slim
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY prefetch.py .
RUN python prefetch.py
COPY pcm.py engine.py server.py ./
DOCKER
	run_check
	assert_status 0 "prefetch.py weights before code passes"
	assert_out_contains "checker reports success" "OK"
}

test_rejects_prefetch_script_after_code() {
	new_fixture
	write_valid_assistant_compose
	write_tts_service
	mkdir -p "$FIXTURE/tts"
	cat >"$FIXTURE/tts/Dockerfile" <<'DOCKER'
FROM python:3.12-slim
COPY pcm.py engine.py server.py ./
COPY prefetch.py .
RUN python prefetch.py
DOCKER
	run_check
	assert_status 1 "prefetch.py after code fails"
	assert_out_contains "weights ordering failure is named" "weights"
}

test_accepts_sentence_transformer_weights_layer() {
	new_fixture
	write_valid_assistant_compose
	mkdir -p "$FIXTURE/embed"
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
  embed:
    build: ./embed
    image: clanka/embed:${CLANKA_TAG_EMBED:-${GIT_SHA:-dev}}
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    pids_limit: 256
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8085/healthz')"]
YAML
	cat >"$FIXTURE/embed/Dockerfile" <<'DOCKER'
FROM python:3.12-slim
ENV HF_HOME=/models
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('all-MiniLM-L6-v2')"
COPY app.py /app/app.py
DOCKER
	run_check
	assert_status 0 "SentenceTransformer weights before code passes"
	assert_out_contains "checker reports success" "OK"
}

test_warns_when_no_weights_layer_is_detected() {
	new_fixture
	write_valid_assistant_compose
	write_tts_service
	mkdir -p "$FIXTURE/tts"
	cat >"$FIXTURE/tts/Dockerfile" <<'DOCKER'
FROM python:3.12-slim
COPY app /app
DOCKER
	run_check
	assert_status 0 "undetected weights only warns"
	assert_out_contains "warning asks for manual verification" "WARN"
}

test_requires_build_context() {
	new_fixture
	write_valid_assistant_compose
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
  wakeword:
    image: clanka/wakeword:${CLANKA_TAG_WAKEWORD:-${GIT_SHA:-dev}}
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    pids_limit: 256
    healthcheck:
      test: ["CMD", "python", "-c", "import socket; socket.create_connection(('127.0.0.1', 10400), 1)"]
YAML
	run_check
	assert_status 1 "an image without a local build fails"
	assert_out_contains "build context failure is named" "build context"
}

test_requires_dockerfile_in_build_context() {
	new_fixture
	write_valid_assistant_compose
	mkdir -p "$FIXTURE/stt"
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
  stt:
    build: ./stt
    image: clanka/stt:${CLANKA_TAG_STT:-${GIT_SHA:-dev}}
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    pids_limit: 256
    healthcheck:
      test: ["CMD", "python", "-c", "import socket; socket.create_connection(('127.0.0.1', 10300), 1)"]
YAML
	run_check
	assert_status 1 "a build context without a Dockerfile fails"
	assert_out_contains "missing Dockerfile is named" "has no Dockerfile"
}

test_requires_cap_drop() {
	new_fixture
	write_valid_assistant_compose
	sed -i '/cap_drop:/,+1d' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "missing cap_drop fails"
	assert_out_contains "cap_drop failure is named" "cap_drop must include ALL"
}

test_requires_no_new_privileges() {
	new_fixture
	write_valid_assistant_compose
	sed -i '/security_opt:/,+1d' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "missing security_opt fails"
	assert_out_contains "no-new-privileges failure is named" "no-new-privileges:true"
}

test_requires_pids_limit() {
	new_fixture
	write_valid_assistant_compose
	sed -i '/pids_limit:/d' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "missing pids_limit fails"
	assert_out_contains "pids_limit failure is named" "pids_limit is required"
}

test_accepts_documented_privilege_exceptions() {
	new_fixture
	write_valid_assistant_compose
	write_privilege_exception_services
	run_check
	assert_status 0 "soloist and dashboard-web need no privilege block"
	assert_out_contains "checker reports success" "OK"
}

test_rejects_unclassified_service() {
	new_fixture
	write_valid_assistant_compose
	mkdir -p "$FIXTURE/metrics"
	printf 'FROM scratch\n' >"$FIXTURE/metrics/Dockerfile"
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
  metrics:
    build: ./metrics
    image: clanka/metrics:${CLANKA_TAG_METRICS:-${GIT_SHA:-dev}}
    restart: unless-stopped
    healthcheck:
      test: ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:9090/healthz"]
      interval: 10s
YAML
	run_check
	assert_status 1 "an unclassified service fails"
	assert_out_contains "classification failure names the lists" "HARDENED_SERVICES"
}

test_rejects_cap_drop_value() {
	new_fixture
	write_valid_assistant_compose
	sed -i 's/^      - ALL$/      - NET_RAW/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "cap_drop with the wrong capability fails"
	assert_out_contains "cap_drop value is named" "cap_drop must include ALL"
}

test_rejects_cap_add_after_cap_drop() {
	new_fixture
	write_valid_assistant_compose
	sed -i 's/^    cap_drop:$/    cap_add:\n      - NET_RAW\n    cap_drop:/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "cap_add defeats cap_drop ALL"
	assert_out_contains "cap_add failure is named" "cap_add is not allowed"
}

test_rejects_no_new_privileges_false() {
	new_fixture
	write_valid_assistant_compose
	sed -i 's/^      - no-new-privileges:true$/      - no-new-privileges:false/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "no-new-privileges:false fails"
	assert_out_contains "the required value is named" "no-new-privileges:true"
}

test_rejects_overriding_security_opt_entry() {
	new_fixture
	write_valid_assistant_compose
	sed -i 's/^      - no-new-privileges:true$/      - no-new-privileges:true\n      - no-new-privileges:false/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a later no-new-privileges override fails"
	assert_out_contains "the override is shown" "no override"
}

test_rejects_duplicate_security_opt_key() {
	new_fixture
	write_valid_assistant_compose
	sed -i 's/^    cap_drop:$/    security_opt:\n      - no-new-privileges:false\n    cap_drop:/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a duplicate security_opt key fails"
	assert_out_contains "duplicate key is named" "security_opt must include no-new-privileges:true exactly once"
}

test_rejects_duplicate_cap_drop_key() {
	new_fixture
	write_valid_assistant_compose
	sed -i 's/^    pids_limit: 256$/    cap_drop:\n      - NET_RAW\n    pids_limit: 256/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a duplicate cap_drop key fails"
	assert_out_contains "duplicate cap_drop is named" "cap_drop must include ALL"
}

test_rejects_privileged() {
	new_fixture
	write_valid_assistant_compose
	sed -i 's/^    pids_limit: 256$/    privileged: true\n    pids_limit: 256/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "privileged:true defeats the capability drop"
	assert_out_contains "privileged failure is named" "privileged is not allowed"
}

test_rejects_pids_limit_values() {
	local value
	for value in 0 1 999999; do
		new_fixture
		write_valid_assistant_compose
		sed -i "s/^    pids_limit: 256$/    pids_limit: $value/" "$FIXTURE/docker-compose.yml"
		run_check
		assert_status 1 "pids_limit $value fails"
		assert_out_contains "pids_limit $value is named" "pids_limit must be 256, not '$value'"
	done
}

test_rejects_duplicate_pids_limit() {
	new_fixture
	write_valid_assistant_compose
	sed -i 's/^    pids_limit: 256$/    pids_limit: 256\n    pids_limit: 0/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a duplicate pids_limit key fails"
	assert_out_contains "duplicate pids_limit is named" "pids_limit must appear exactly once"
}

test_accepts_commented_privilege_keys() {
	new_fixture
	write_valid_assistant_compose
	sed -i \
		-e 's|^    build: \./assistant$|    build: ./assistant   # local context|' \
		-e 's/^    restart: unless-stopped$/    restart: unless-stopped   # deploy policy/' \
		-e 's/^    security_opt:$/    security_opt:   # no privilege gain/' \
		-e 's/^      - no-new-privileges:true$/      - no-new-privileges:true   # exec only/' \
		-e 's/^    cap_drop:$/    cap_drop:   # no capabilities/' \
		-e 's/^      - ALL$/      - ALL   # drop every capability/' \
		-e 's/^    pids_limit: 256$/    pids_limit: 256   # explicit/' \
		-e 's/^    healthcheck:$/    healthcheck:   # required/' \
		"$FIXTURE/docker-compose.yml"
	run_check
	assert_status 0 "commented keys and list items pass"
	assert_out_contains "checker reports success" "OK"
}

write_commented_web_search() {
	mkdir -p "$FIXTURE/searxng"
	printf 'FROM scratch\n' >"$FIXTURE/searxng/Dockerfile"
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
  web-search:  # internal search, added later
    build: ./searxng
    image: clanka/web-search:${CLANKA_TAG_WEB_SEARCH:-${GIT_SHA:-dev}}
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    pids_limit: 256
    healthcheck:
      test: ["CMD", "true"]
YAML
}

test_commented_service_key_is_enumerated() {
	new_fixture
	write_valid_assistant_compose
	write_commented_web_search
	# The commented service is the one missing cap_drop; a hidden service would pass.
	sed -i '/^  web-search:  #/,$ { /^    cap_drop:$/,+1d; }' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a commented service key is still checked"
	assert_out_contains "the commented service is named" "web-search: cap_drop must include ALL"
}

test_commented_service_key_cannot_lend_options() {
	new_fixture
	write_valid_assistant_compose
	write_commented_web_search
	# assistant lacks cap_drop; the next service must not supply it by merge.
	sed -i '/^  assistant:/,/^  web-search:/{/^    cap_drop:$/d;/^      - ALL$/d;}' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "assistant still fails without its own cap_drop"
	assert_out_contains "assistant did not absorb the next service" "assistant: cap_drop must include ALL"
}

test_rejects_unclassified_commented_service() {
	new_fixture
	write_valid_assistant_compose
	mkdir -p "$FIXTURE/metrics"
	printf 'FROM scratch\n' >"$FIXTURE/metrics/Dockerfile"
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
  metrics:  # internal telemetry, added later
    build: ./metrics
    image: clanka/metrics:${CLANKA_TAG_METRICS:-${GIT_SHA:-dev}}
    restart: unless-stopped
    healthcheck:
      test: ["CMD", "true"]
YAML
	run_check
	assert_status 1 "an unclassified service with a commented key fails"
	assert_out_contains "classification failure names the lists" "metrics: add it to HARDENED_SERVICES"
}

test_list_parsing_stops_at_other_keys() {
	new_fixture
	write_valid_assistant_compose
	# Only security_opt is false; the only true entry belongs to cap_drop. A scan
	# that runs past a commented sibling key would credit it to security_opt.
	sed -i 's/^      - no-new-privileges:true$/      - no-new-privileges:false/' "$FIXTURE/docker-compose.yml"
	sed -i 's/^    cap_drop:$/    cap_drop:   # hardened/' "$FIXTURE/docker-compose.yml"
	sed -i 's/^      - ALL$/      - no-new-privileges:true/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a list item from the next key is not borrowed"
	assert_out_contains "security_opt stops at the commented cap_drop key" "security_opt must include no-new-privileges:true"
	assert_out_contains "cap_drop is still parsed" "cap_drop must include ALL"
}

test_requires_no_new_privileges_on_soloist() {
	new_fixture
	write_valid_assistant_compose
	write_privilege_exception_services
	sed -i '/^  soloist:/,/^  dashboard-web:/{/^    security_opt:$/d;/^      - no-new-privileges:true$/d;}' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "soloist must keep its documented no-new-privileges"
	assert_out_contains "soloist is named" "soloist: security_opt must include no-new-privileges:true"
}

test_real_compose_file_passes() {
	OUT="$TMP/output.real"
	(cd "$REPO_ROOT" && bash scripts/check-compose.sh) >"$OUT" 2>&1
	STATUS=$?
	assert_status 0 "the checked-in compose file passes"
	assert_out_contains "the full stack, including optional services, is checked" "17 service(s)"
}

write_assistant_web_search_health_dep() {
	mkdir -p "$FIXTURE/assistant"
	printf 'FROM scratch\n' >"$FIXTURE/assistant/Dockerfile"
	cat >"$FIXTURE/docker-compose.yml" <<'YAML'
services:
  assistant:
    build: ./assistant
    image: clanka/assistant:${CLANKA_TAG_ASSISTANT:-${GIT_SHA:-dev}}
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    pids_limit: 256
    healthcheck:
      test: ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/healthz"]
      interval: 10s
    depends_on:
      web-search:
        condition: service_healthy
YAML
}

write_lights_service() {
	mkdir -p "$FIXTURE/lights"
	printf 'FROM python:3.12-slim\n' >"$FIXTURE/lights/Dockerfile"
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
  lights:
    build:
      context: ./lights
    image: clanka/lights:${CLANKA_TAG_LIGHTS:-${GIT_SHA:-dev}}
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    pids_limit: 256
    volumes:
      - /run/dbus/system_bus_socket:/run/dbus/system_bus_socket
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8790/healthz', timeout=2)"]
YAML
}

write_voice_service() {
	mkdir -p "$FIXTURE/voice"
	printf 'FROM alpine:3.22\n' >"$FIXTURE/voice/Dockerfile"
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
  voice:
    build:
      context: ./voice
    image: clanka/voice:${CLANKA_TAG_VOICE:-${GIT_SHA:-dev}}
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    pids_limit: 256
    environment:
      VOICE_BUSY_ADDR: "127.0.0.1:${CLANKA_VOICE_BUSY_PORT:-8789}"
    healthcheck:
      test: ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8788/healthz"]
YAML
}

# The T-05 core fixture: the two named volumes, five private networks, loopback
# publications and the full credential mapping. Tests mutate one rule at a time.
write_core_service() {
	mkdir -p "$FIXTURE/core"
	printf 'FROM scratch\n' >"$FIXTURE/core/Dockerfile"
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
  core:
    build:
      context: ./core
    image: clanka/core:${CLANKA_TAG_CORE:-${GIT_SHA:-dev}}
    restart: unless-stopped
    init: true
    user: "10000:10000"
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    pids_limit: 256
    mem_limit: 2g
    read_only: true
    tmpfs:
      - /tmp:mode=1777,size=256m
      - /run:mode=1777,size=32m
    networks: [core-egress, core-search, core-extract, core-voice, core-lights]
    ports:
      - "127.0.0.1:${CLANKA_CORE_API_PORT:-8642}:8642"
      - "127.0.0.1:${CLANKA_CORE_WEBAPP_PORT:-9120}:9120"
    environment:
      API_SERVER_ENABLED: "true"
      API_SERVER_HOST: "0.0.0.0"
      API_SERVER_PORT: "8642"
      API_SERVER_KEY: ${CLANKA_CORE_API_KEY:-}
      VOICE_MCP_TOKEN: ${VOICE_MCP_TOKEN:-}
      OPENCODE_GO_API_KEY: ${OPENCODE_GO_API_KEY:-}
      SEARXNG_URL: "http://web-search:8080"
      FIRECRAWL_API_URL: "http://firecrawl-api:3002"
      HERMES_WRITE_SAFE_ROOT: "/workspace:/opt/data/SOUL.md:/opt/data/memories:/opt/data/skills"
      HERMES_DASHBOARD_BASIC_AUTH_USERNAME: ${CLANKA_CORE_WEBAPP_USERNAME:-}
      HERMES_DASHBOARD_BASIC_AUTH_PASSWORD: ${CLANKA_CORE_WEBAPP_PASSWORD:-}
      HERMES_DASHBOARD_BASIC_AUTH_SECRET: ${CLANKA_CORE_WEBAPP_SECRET:-}
      CLANKA_CORE_WEBAPP_PUBLIC_URL: ${CLANKA_CORE_WEBAPP_PUBLIC_URL:-}
      HERMES_DASHBOARD_FILES_ROOT: "/workspace"
    volumes:
      - hermes-home:/opt/data
      - hermes-workspace:/workspace
    healthcheck:
      test: ["CMD", "/opt/hermes/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8642/health', timeout=2)"]
      interval: 10s
networks:
  core-egress:
  core-search:
    internal: true
  core-extract:
    internal: true
  core-voice:
    internal: true
  core-lights:
    internal: true
YAML
}

# The Firecrawl API fixture: the one Firecrawl service the core may reach.
write_firecrawl_service() {
	mkdir -p "$FIXTURE/firecrawl"
	printf 'FROM scratch\n' >"$FIXTURE/firecrawl/Dockerfile.api"
	# write_core_service ends with the top-level networks block, so the new
	# service must be inserted before it, not appended after it.
	cat >"$FIXTURE/firecrawl-block.yml" <<'YAML'
  firecrawl-api:
    build:
      context: ./firecrawl
      dockerfile: Dockerfile.api
    image: clanka/firecrawl-api:${CLANKA_TAG_FIRECRAWL_API:-${GIT_SHA:-dev}}
    restart: unless-stopped
    init: true
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    pids_limit: 256
    networks: [core-extract, extract-backend, extract-egress]
    healthcheck:
      test: ["CMD", "curl", "-fsS", "-o", "/dev/null", "http://127.0.0.1:3002/"]
      interval: 15s
YAML
	awk -v block="$FIXTURE/firecrawl-block.yml" '
		/^networks:[[:space:]]*$/ && !inserted {
			while ((getline line < block) > 0) print line
			inserted = 1
		}
		{ print }
	' "$FIXTURE/docker-compose.yml" >"$FIXTURE/docker-compose.new"
	mv "$FIXTURE/docker-compose.new" "$FIXTURE/docker-compose.yml"
}

test_accepts_firecrawl_extract_stack() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	write_firecrawl_service
	run_check
	assert_status 0 "core plus an internal Firecrawl API passes"
	assert_out_contains "checker reports success" "OK"
}

test_rejects_firecrawl_host_port() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	write_firecrawl_service
	sed -i '/^  firecrawl-api:/,$ s|^    pids_limit: 256$|    pids_limit: 256\n    ports:\n      - "127.0.0.1:3002:3002"|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a host publication on Firecrawl fails"
	assert_out_contains "the private Firecrawl rule is named" "firecrawl-api: must publish no host ports"
}

test_rejects_firecrawl_host_network() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	write_firecrawl_service
	sed -i '/^  firecrawl-api:/,$ s|^    pids_limit: 256$|    pids_limit: 256\n    network_mode: host|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "host networking on Firecrawl fails"
	assert_out_contains "the Firecrawl host-escape rule is named" "firecrawl-api: network_mode is not allowed on a Firecrawl service"
}

test_rejects_firecrawl_privileged() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	write_firecrawl_service
	sed -i '/^  firecrawl-api:/,$ s|^    pids_limit: 256$|    pids_limit: 256\n    privileged: true|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a privileged Firecrawl service fails"
	assert_out_contains "the Firecrawl host-escape rule is named" "firecrawl-api: privileged is not allowed on a Firecrawl service"
}

test_rejects_whole_home_write_root() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i 's|HERMES_WRITE_SAFE_ROOT: "/workspace:/opt/data/SOUL.md:/opt/data/memories:/opt/data/skills"|HERMES_WRITE_SAFE_ROOT: "/workspace:/opt/data"|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a whole-home write root fails"
	assert_out_contains "the narrow write-root rule is named" "core: HERMES_WRITE_SAFE_ROOT must be"
}

test_rejects_core_depends_on_firecrawl() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	write_firecrawl_service
	sed -i '/^    networks: \[core-egress, core-search, core-extract, core-voice, core-lights\]$/a\    depends_on:\n      firecrawl-api:\n        condition: service_started' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "core gated on Firecrawl fails"
	assert_out_contains "the optional-extract rule is named" "core: Firecrawl must not be a depends_on entry"
}

test_requires_local_firecrawl_url_on_core() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i 's|FIRECRAWL_API_URL: "http://firecrawl-api:3002"|FIRECRAWL_API_URL: "https://api.firecrawl.dev"|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a hosted Firecrawl URL on core fails"
	assert_out_contains "the private Firecrawl URL is named" "FIRECRAWL_API_URL must point at the private firecrawl-api service"
}

test_accepts_core_isolation_policy() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	run_check
	assert_status 0 "the core isolation policy passes"
	assert_out_contains "checker reports success" "OK"
}

test_rejects_core_host_bind() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^      - hermes-workspace:\/workspace$/a\      - /var/run/docker.sock:/var/run/docker.sock' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a Docker socket bind on core fails"
	assert_out_contains "the core volume boundary is named" "core: volumes must be exactly"
}

test_rejects_core_bluez_mount() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^      - hermes-home:\/opt\/data$/a\      - /run/dbus/system_bus_socket:/run/dbus/system_bus_socket' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "the BlueZ system bus on core fails"
	assert_out_contains "the core volume boundary is named" "core: volumes must be exactly"
	assert_out_contains "the BlueZ reservation is also named" "BlueZ system-bus mount is reserved"
}

test_rejects_core_pulse_socket() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^      - hermes-workspace:\/workspace$/a\      - /run/user/1000/pulse:/run/pulse:ro' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a Pulse socket on core fails"
	assert_out_contains "the core volume boundary is named" "core: volumes must be exactly"
}

test_rejects_core_missing_workspace_volume() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '\|^      - hermes-workspace:/workspace$|d' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "core without its workspace volume fails"
	assert_out_contains "both named volumes are required" "core: volumes must be exactly"
}

test_rejects_core_non_loopback_publication() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i 's|"127.0.0.1:${CLANKA_CORE_API_PORT:-8642}:8642"|"0.0.0.0:${CLANKA_CORE_API_PORT:-8642}:8642"|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a LAN-bound core publication fails"
	assert_out_contains "the loopback rule is named" "core: host publication must bind 127.0.0.1"
}

test_rejects_core_host_network() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^    init: true$/a\    network_mode: host' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "host networking on core fails"
	assert_out_contains "the host-feature rule is named" "core: network_mode is not allowed"
}

test_requires_core_least_privilege_flags() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i 's/^    read_only: true$/    read_only: false/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "core without a read-only root fails"
	assert_out_contains "the read-only rule is named" "core: read_only must be true"
}

test_requires_core_unprivileged_user() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i 's/^    user: "10000:10000"$/    user: "0:0"/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "core running as root fails"
	assert_out_contains "the unprivileged user is named" "core: user must be 10000:10000"
}

test_rejects_core_host_pid() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^    init: true$/a\    pid: host' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a host PID namespace on core fails"
	assert_out_contains "the host-feature rule is named" "core: pid is not allowed"
}

test_rejects_core_extra_network() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i 's|networks: \[core-egress, core-search, core-extract, core-voice, core-lights\]|networks: [default, core-egress, core-search, core-extract, core-voice, core-lights]|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "core on the default network fails"
	assert_out_contains "the exact network set is named" "core: networks must be exactly"
}

test_requires_core_private_network_links() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^  core-search:/,/^  core-voice:/ s/^    internal: true$/    internal: false/' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a non-internal core sibling link fails"
	assert_out_contains "the private link is named" "core-search: must be internal: true"
}

test_rejects_internal_core_egress() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^  core-egress:$/a\    internal: true' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "an internal core egress bridge fails"
	assert_out_contains "the egress exception is named" "core-egress: must not be internal"
}

test_rejects_core_foreign_integration_credential() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^      OPENCODE_GO_API_KEY:/a\      OPENROUTER_API_KEY: ${OPENROUTER_API_KEY:-}' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a foreign provider key on core fails"
	assert_out_contains "the credential allowlist is named" "core: environment key OPENROUTER_API_KEY is not allowed"
}

test_rejects_core_files_root_in_home() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i 's|HERMES_DASHBOARD_FILES_ROOT: "/workspace"|HERMES_DASHBOARD_FILES_ROOT: "/opt/data"|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a Webapp file root inside the durable home fails"
	assert_out_contains "the T-03 file boundary is named" "HERMES_DASHBOARD_FILES_ROOT must be /workspace"
}

test_rejects_core_missing_webapp_auth() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^      HERMES_DASHBOARD_BASIC_AUTH_SECRET:/d' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "core without the Webapp sign-in secret fails"
	assert_out_contains "the missing sign-in key is named" "HERMES_DASHBOARD_BASIC_AUTH_SECRET must be mapped"
}

test_rejects_core_literal_secret() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i 's|API_SERVER_KEY: ${CLANKA_CORE_API_KEY:-}|API_SERVER_KEY: fixture-literal-secret|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a literal API key in the compose file fails"
	assert_out_contains "the interpolation rule is named" "API_SERVER_KEY must come from the private Compose environment"
}

test_rejects_core_credential_on_another_service() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^  assistant:/,/^  core:/ s|^    pids_limit: 256$|    pids_limit: 256\n    environment:\n      OPENCODE_GO_API_KEY: ${OPENCODE_GO_API_KEY:-}|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "the model provider key on the legacy assistant fails"
	assert_out_contains "the core-only credential is named" "OPENCODE_GO_API_KEY is reserved for the Hermes core"
}

test_rejects_other_service_on_core_network() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^  assistant:/,/^  core:/{/^    pids_limit: 256$/a\    networks: [default, core-egress]
}' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "the legacy assistant on core-egress fails"
	assert_out_contains "the reservation is named" "core-egress is reserved for the Hermes core"
}

test_accepts_lights_system_bus_mount() {
	new_fixture
	write_valid_assistant_compose
	write_lights_service
	run_check
	assert_status 0 "lights may own the BlueZ mount"
	assert_out_contains "checker reports success" "OK"
}

test_requires_lights_system_bus_mount() {
	new_fixture
	write_valid_assistant_compose
	write_lights_service
	sed -i '\|/run/dbus/system_bus_socket|d' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "lights without the BlueZ mount fails"
	assert_out_contains "missing lights mount is named" "lights: the resident BLE service must mount"
}

test_rejects_system_bus_mount_on_another_service() {
	new_fixture
	write_valid_assistant_compose
	write_lights_service
	write_voice_service
	sed -i '/^  voice:/a\    volumes:\n      - /run/dbus/system_bus_socket:/run/dbus/system_bus_socket' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "voice with the BlueZ mount fails"
	assert_out_contains "widened mount is named" "voice: the BlueZ system-bus mount is reserved"
}

test_rejects_web_search_health_dependency() {
	new_fixture
	write_assistant_web_search_health_dep
	run_check
	assert_status 1 "assistant with a web-search health gate fails"
	assert_out_contains "the reintroduced web-search dependency is named" "web-search must not be a depends_on"
}

test_rejects_core_quoted_foreign_env_key() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^      OPENCODE_GO_API_KEY:/a\      "OPENROUTER_API_KEY": ${OPENROUTER_API_KEY:-}' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a quoted foreign provider key on core fails"
	assert_out_contains "the quoted key is caught" "core: environment key OPENROUTER_API_KEY is not allowed"
}

test_rejects_inline_core_credential_on_another_service() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^  assistant:/,/^  core:/ s|^    pids_limit: 256$|    pids_limit: 256\n    environment: ["OPENCODE_GO_API_KEY=leak"]|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "an inline core-only credential on another service fails"
	assert_out_contains "the inline env bypass is caught" "OPENCODE_GO_API_KEY is reserved for the Hermes core"

	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^  assistant:/,/^  core:/ s|^    pids_limit: 256$|    pids_limit: 256\n    environment: [\n      "OPENCODE_GO_API_KEY=leak",\n    ]|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a multi-line flow core-only credential on another service fails"
	assert_out_contains "the multi-line flow bypass is caught" "OPENCODE_GO_API_KEY is reserved for the Hermes core"
}

test_rejects_core_yaml_merge_and_extends() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^    init: true$/a\    <<: *shared' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "YAML merge key on core fails"
	assert_out_contains "merge key is named" "YAML merge keys"

	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^    init: true$/a\    extends:\n      service: base' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "extends on core fails"
	assert_out_contains "extends is named" "extends is not allowed"
}

test_rejects_core_extra_port_and_host_escape_keys() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/127.0.0.1:\${CLANKA_CORE_WEBAPP_PORT:-9120}:9120/a\      - "127.0.0.1:9999:9999"' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "an extra loopback publication on core fails"
	assert_out_contains "the extra port is named" "unexpected host publication"

	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^    init: true$/a\    device_cgroup_rules:\n      - "c 1:3 rwm"' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "device_cgroup_rules on core fails"
	assert_out_contains "device_cgroup_rules is named" "core: device_cgroup_rules is not allowed"
}

test_voice_requires_no_host_publications() {
	new_fixture
	write_valid_assistant_compose
	write_voice_service
	run_check
	assert_status 0 "voice with container-loopback VOICE_BUSY_ADDR and zero host ports passes"
}

test_rejects_voice_any_host_publication() {
	new_fixture
	write_valid_assistant_compose
	write_voice_service
	sed -i '/^    pids_limit: 256$/a\    ports:\n      - "127.0.0.1:8789:8789"' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "publishing voice port 8789 on internal networks fails"
	assert_out_contains "zero host ports rule is named" "voice: must not publish host ports"

	new_fixture
	write_valid_assistant_compose
	write_voice_service
	sed -i '/^    pids_limit: 256$/a\    ports:\n      - "127.0.0.1:8788:8788"' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "publishing voice MCP port 8788 fails"
	assert_out_contains "MCP port privacy is named" "voice: must not publish host ports"
}

test_rejects_voice_non_loopback_busy_addr() {
	new_fixture
	write_valid_assistant_compose
	write_voice_service
	sed -i 's|VOICE_BUSY_ADDR: "127.0.0.1:${CLANKA_VOICE_BUSY_PORT:-8789}"|VOICE_BUSY_ADDR: ":8789"|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a non-loopback VOICE_BUSY_ADDR fails"
	assert_out_contains "container loopback rule is named" "voice: VOICE_BUSY_ADDR must bind container loopback"

	new_fixture
	write_valid_assistant_compose
	write_voice_service
	sed -i '/VOICE_BUSY_ADDR:/d' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "missing VOICE_BUSY_ADDR fails"
	assert_out_contains "missing VOICE_BUSY_ADDR is named" "voice: VOICE_BUSY_ADDR must be configured"

	new_fixture
	write_valid_assistant_compose
	write_voice_service
	sed -i '/^    environment:$/,+1c\    environment: {VOICE_BUSY_ADDR: "0.0.0.0:8789"}' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "flow-map VOICE_BUSY_ADDR fails closed"
	assert_out_contains "flow-map bypass is rejected" "voice: VOICE_BUSY_ADDR must bind container loopback"
}

test_rejects_dbus_directory_mount_on_another_service() {
	new_fixture
	write_valid_assistant_compose
	write_voice_service
	sed -i '/^  voice:/,$ s|^    pids_limit: 256$|    pids_limit: 256\n    volumes:\n      - /run/dbus:/run/dbus:ro|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a /run/dbus directory mount on voice fails"
	assert_out_contains "the D-Bus reservation is named" "BlueZ system-bus mount is reserved"

	new_fixture
	write_valid_assistant_compose
	write_voice_service
	sed -i '/^  voice:/,$ s|^    pids_limit: 256$|    pids_limit: 256\n    volumes:\n      - type: bind\n        source: /run/dbus\n        target: /run/dbus|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a long-syntax /run/dbus mount on voice fails"
	assert_out_contains "the long-syntax D-Bus mount is caught" "BlueZ system-bus mount is reserved"

	new_fixture
	write_valid_assistant_compose
	write_voice_service
	sed -i '/^  voice:/,$ s|^    pids_limit: 256$|    pids_limit: 256\n    volumes: [{type: bind, source: /run/dbus, target: /data}]|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "an inline flow /run/dbus mount to a different target fails"
	assert_out_contains "the inline flow target-rename bypass is caught" "BlueZ system-bus mount is reserved"

	new_fixture
	write_valid_assistant_compose
	write_voice_service
	sed -i '/^  voice:/,$ s|^    pids_limit: 256$|    pids_limit: 256\n    volumes: [{"type": "bind", "source": "/run/dbus", "target": "/run/dbus"}]|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "a double-quoted inline flow /run/dbus mount on voice fails"
	assert_out_contains "the quoted inline flow D-Bus mount is caught" "BlueZ system-bus mount is reserved"

	new_fixture
	write_valid_assistant_compose
	write_voice_service
	sed -i '/^  voice:/,$ s|^    pids_limit: 256$|    pids_limit: 256\n    volumes: [{type: bind, source: /run/dbus, target: /run/dbus, read_only: true}]|' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "an inline flow /run/dbus mount with read_only fails"
	assert_out_contains "the extra-field inline flow D-Bus mount is caught" "BlueZ system-bus mount is reserved"

	new_fixture
	write_valid_assistant_compose
	write_lights_service
	sed -i '/system_bus_socket$/a\      - /run/dbus:/run/dbus:ro' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "lights with an additional /run/dbus directory mount fails"
	assert_out_contains "the widened D-Bus mount on lights is caught" "BlueZ system-bus mount may appear exactly once"
}

test_rejects_core_volume_driver_opts() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
volumes:
  hermes-home:
    driver_opts:
      type: none
      o: bind
      device: /
YAML
	run_check
	assert_status 1 "driver_opts on a core named volume fails"
	assert_out_contains "the volume driver_opts check is named" "hermes-home: core named volume must not set driver, driver_opts, external or name"

	new_fixture
	write_valid_assistant_compose
	write_core_service
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
volumes:
  hermes-home: {driver_opts: {type: none, o: bind, device: /}}
YAML
	run_check
	assert_status 1 "inline driver_opts on a core named volume fails"
	assert_out_contains "inline volume options are caught" "hermes-home: core named volume must not set inline options"

	new_fixture
	write_valid_assistant_compose
	write_core_service
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
volumes:
  hermes-home:
    name: clanka_assistant-data
YAML
	run_check
	assert_status 1 "name alias on a core named volume fails"
	assert_out_contains "volume name alias is caught" "hermes-home: core named volume must not set driver, driver_opts, external or name"

	new_fixture
	write_valid_assistant_compose
	write_core_service
	cat >>"$FIXTURE/docker-compose.yml" <<'YAML'
x-vol: &hostbind
  driver_opts: {type: none, o: bind, device: /}
volumes:
  hermes-home:
    <<: *hostbind
YAML
	run_check
	assert_status 1 "YAML merge key on a core named volume fails"
	assert_out_contains "top-level volume merge key is caught" "YAML merge keys"
}

test_rejects_core_network_external_override() {
	new_fixture
	write_valid_assistant_compose
	write_core_service
	sed -i '/^  core-search:/a\    external: true' "$FIXTURE/docker-compose.yml"
	run_check
	assert_status 1 "external override on core-search fails"
	assert_out_contains "the external override is named" "core-search: external or custom network overrides are not allowed"
}

run_test() {
	printf '== %s\n' "$1"
	"$1"
}

run_test test_accepts_the_current_conventions
run_test test_requires_sha_image_tag
run_test test_requires_restart_policy
run_test test_requires_healthcheck
run_test test_rejects_internet_healthcheck
run_test test_accepts_weights_before_code_copy
run_test test_rejects_code_copy_before_weights
run_test test_accepts_prefetch_script_weights_layer
run_test test_rejects_prefetch_script_after_code
run_test test_accepts_sentence_transformer_weights_layer
run_test test_warns_when_no_weights_layer_is_detected
run_test test_requires_build_context
run_test test_requires_dockerfile_in_build_context
run_test test_requires_cap_drop
run_test test_requires_no_new_privileges
run_test test_requires_pids_limit
run_test test_accepts_documented_privilege_exceptions
run_test test_rejects_unclassified_service
run_test test_rejects_cap_drop_value
run_test test_rejects_cap_add_after_cap_drop
run_test test_rejects_no_new_privileges_false
run_test test_rejects_overriding_security_opt_entry
run_test test_rejects_duplicate_security_opt_key
run_test test_rejects_duplicate_cap_drop_key
run_test test_rejects_privileged
run_test test_rejects_pids_limit_values
run_test test_rejects_duplicate_pids_limit
run_test test_accepts_commented_privilege_keys
run_test test_commented_service_key_is_enumerated
run_test test_commented_service_key_cannot_lend_options
run_test test_rejects_unclassified_commented_service
run_test test_list_parsing_stops_at_other_keys
run_test test_requires_no_new_privileges_on_soloist
run_test test_real_compose_file_passes
run_test test_accepts_lights_system_bus_mount
run_test test_requires_lights_system_bus_mount
run_test test_rejects_system_bus_mount_on_another_service
run_test test_voice_requires_no_host_publications
run_test test_rejects_voice_any_host_publication
run_test test_rejects_voice_non_loopback_busy_addr
run_test test_rejects_web_search_health_dependency
run_test test_accepts_firecrawl_extract_stack
run_test test_rejects_firecrawl_host_port
run_test test_rejects_firecrawl_host_network
run_test test_rejects_firecrawl_privileged
run_test test_rejects_whole_home_write_root
run_test test_rejects_core_depends_on_firecrawl
run_test test_requires_local_firecrawl_url_on_core
run_test test_accepts_core_isolation_policy
run_test test_rejects_core_host_bind
run_test test_rejects_core_bluez_mount
run_test test_rejects_core_pulse_socket
run_test test_rejects_core_missing_workspace_volume
run_test test_rejects_core_non_loopback_publication
run_test test_rejects_core_host_network
run_test test_requires_core_least_privilege_flags
run_test test_requires_core_unprivileged_user
run_test test_rejects_core_host_pid
run_test test_rejects_core_extra_network
run_test test_requires_core_private_network_links
run_test test_rejects_internal_core_egress
run_test test_rejects_core_foreign_integration_credential
run_test test_rejects_core_files_root_in_home
run_test test_rejects_core_missing_webapp_auth
run_test test_rejects_core_literal_secret
run_test test_rejects_core_credential_on_another_service
run_test test_rejects_other_service_on_core_network
run_test test_rejects_core_quoted_foreign_env_key
run_test test_rejects_inline_core_credential_on_another_service
run_test test_rejects_core_yaml_merge_and_extends
run_test test_rejects_core_extra_port_and_host_escape_keys
run_test test_rejects_dbus_directory_mount_on_another_service
run_test test_rejects_core_volume_driver_opts
run_test test_rejects_core_network_external_override

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]
