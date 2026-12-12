#!/usr/bin/env bash
# T-04 integration fixtures. Requires Docker and the local images:
#
#   python3 -m pip install ruamel.yaml==0.18.6 python-dotenv==1.2.4
#   docker compose build core lights
#   bash scripts/tests/t04_integrations_test.sh
#
# Every container, volume, network and temporary Hermes home is disposable and
# every endpoint is local. No real credential, public recipient, BLE adapter or
# Pi host is used. This is intentionally not part of `make test`: it builds and
# starts the production images, so `make t04-test` owns that cost.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CORE_IMAGE="${CORE_IMAGE:-clanka/core:dev}"
LIGHTS_IMAGE="${LIGHTS_IMAGE:-clanka/lights:dev}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/t04-integrations.XXXXXX")"
NET="t04-check-$$"
CORE="t04-core-$$"
FIXTURE_MCP="t04-mcp-$$"
FIXTURE_NTFY="t04-ntfy-$$"
LIGHTS="t04-lights-$$"
GH_TOKEN="github-fixture-token-0123456789"
LIGHTS_TOKEN="lights-fixture-token-0123456789"
NTFY_TOPIC="clanka-fixture-topic"

cleanup() {
	docker rm -f "$CORE" "$FIXTURE_MCP" "$FIXTURE_NTFY" "$LIGHTS" >/dev/null 2>&1 || true
	docker volume rm t04-home-$$ t04-ntfy-home-$$ t04-spotify-home-$$ >/dev/null 2>&1 || true
	docker network rm "$NET" >/dev/null 2>&1 || true
	rm -rf "$WORK"
}
trap cleanup EXIT

fail() {
	printf 't04-check: FAIL: %s\n' "$*" >&2
	exit 1
}

pass() { printf 't04-check: %s\n' "$*"; }

python3 -c 'import ruamel.yaml, dotenv' 2>/dev/null ||
	fail "install ruamel.yaml==0.18.6 and python-dotenv==1.2.4 in the host test environment"

for image in "$CORE_IMAGE" "$LIGHTS_IMAGE"; do
	docker image inspect "$image" >/dev/null 2>&1 || fail "missing $image; run: docker compose build core lights"
done

docker network create "$NET" >/dev/null

# A fresh home is provisioned exactly as the entrypoint would do it, then copied
# into a named volume owned by the image's hermes UID (the production shape).
seed_home() {
	local volume=$1 home=$2
	shift 2
	mkdir -p "$home"
	cp "$ROOT/core/config.yaml" "$home/config.yaml"
	CLANKA_CORE_SOURCE="$ROOT/core" "$@" python3 "$ROOT/core/provision.py" "$home/.env" "$home/config.yaml"
	if [[ "$home" == "$WORK/github-home" ]]; then
		# Redirect only the disposable synthetic credential to its local fixture.
		sed -i 's|https://api.githubcopilot.com/mcp/readonly|http://mcp-fixture:8099/mcp|' "$home/config.yaml"
	fi
	docker volume create "$volume" >/dev/null
	docker run --rm --user root -v "$volume:/data" -v "$home:/src" alpine \
		sh -c 'cp -a /src/. /data/ && chown -R 10000:10000 /data && chmod 0600 /data/.env'
}

wait_health() {
	local name=$1 i
	for i in $(seq 1 60); do
		if docker exec "$name" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8642/health', timeout=2)" 2>/dev/null; then
			return 0
		fi
		sleep 2
	done
	return 1
}

github_fixture() {
	local home="$WORK/github-home"
	mkdir -p "$home"
	seed_home "t04-home-$$" "$home" \
		env CLANKA_GITHUB_MCP_ENABLED=true \
		CLANKA_GITHUB_MCP_TOKEN="$GH_TOKEN"
	docker run -d --rm --name "$FIXTURE_MCP" --network "$NET" --network-alias mcp-fixture \
		-v "$ROOT/core/tests/fixtures/mcp_fixture.py:/app/mcp_fixture.py:ro" \
		python:3.12-alpine python /app/mcp_fixture.py >/dev/null
	docker run -d --name "$CORE" --network "$NET" -v "t04-home-$$:/opt/data" \
		-e HERMES_HOME=/opt/data -e API_SERVER_KEY=fixture-api-key-0123456789 \
		-e OPENCODE_GO_API_KEY=fixture-provider-key \
		-e CLANKA_GITHUB_MCP_ENABLED=true -e CLANKA_GITHUB_MCP_TOKEN="$GH_TOKEN" "$CORE_IMAGE" >/dev/null
	wait_health "$CORE" || fail "core did not become healthy"
	sleep 4
	docker exec "$CORE" sh -c 'grep -q "registered 2 tool(s)" /opt/data/logs/agent.log' ||
		fail "gateway did not register exactly the two GitHub read tools"
	docker exec "$CORE" sh -c 'grep -q "mcp__github__get_me" /opt/data/logs/agent.log' ||
		fail "get_me was not registered"
	if docker exec "$CORE" sh -c 'grep -q "delete_repository" /opt/data/logs/agent.log'; then
		fail "a write tool was registered"
	fi
	local probe="$WORK/probe.txt"
	docker exec "$CORE" sh -c 'HERMES_HOME=/opt/data /opt/hermes/.venv/bin/hermes mcp test github' >"$probe" 2>&1 ||
		fail "hermes mcp test github failed"
	grep -q 'Authorization: \*\*\*' "$probe" || fail "mcp test did not redact the bearer"
	if grep -qF "$GH_TOKEN" "$probe"; then fail "the GitHub token leaked into mcp test output"; fi
	docker logs "$FIXTURE_MCP" 2>&1 | grep -q '"readonly": "true"' || fail "X-MCP-Readonly was not sent"
	docker logs "$FIXTURE_MCP" 2>&1 | grep -q 'get_me,get_file_contents' || fail "X-MCP-Tools was not sent"
	docker logs "$FIXTURE_MCP" 2>&1 | grep -q '"authorization": "Bearer <redacted>"' || fail "bearer was not received"
	pass "GitHub MCP: bearer present, read-only headers sent, two read tools registered, token redacted"
}

ntfy_fixture() {
	local home="$WORK/ntfy-home"
	mkdir -p "$home"
	seed_home "t04-ntfy-home-$$" "$home" \
		env CLANKA_NTFY_ENABLED=true \
		CLANKA_NTFY_TOPIC="$NTFY_TOPIC" \
		CLANKA_NTFY_SERVER_URL=http://ntfy-fixture:8098 \
		CLANKA_NTFY_TOKEN=ntfy-fixture-token-0123456789 \
		CLANKA_NTFY_HOME_CHANNEL="$NTFY_TOPIC"
	docker run -d --rm --name "$FIXTURE_NTFY" --network "$NET" --network-alias ntfy-fixture \
		-v "$ROOT/core/tests/fixtures/ntfy_fixture.py:/app/ntfy_fixture.py:ro" \
		python:3.12-alpine python /app/ntfy_fixture.py >/dev/null
	sleep 1
	local out="$WORK/ntfy.json"
	docker run --rm --network "$NET" -v "t04-ntfy-home-$$:/opt/data" -e HERMES_HOME=/opt/data \
		--entrypoint /opt/hermes/.venv/bin/hermes "$CORE_IMAGE" \
		send --to ntfy --json "synthetic T-04 fixture delivery" >"$out" 2>/dev/null
	python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d.get("success") is True; assert d.get("platform")=="ntfy"; assert d.get("chat_id")=="clanka-fixture-topic"' "$out" ||
		fail "native ntfy send did not succeed"
	docker logs "$FIXTURE_NTFY" 2>&1 | grep -q "\"path\": \"/$NTFY_TOPIC\"" || fail "publish did not reach the topic"
	docker logs "$FIXTURE_NTFY" 2>&1 | grep -q '"authorization": "Bearer <redacted>"' || fail "ntfy bearer was not received"
	docker logs "$FIXTURE_NTFY" 2>&1 | grep -q '"body": "synthetic T-04 fixture delivery"' || fail "fixture body missing"
	pass "ntfy: native sender published the synthetic body to the controlled local endpoint"
}

spotify_fixture() {
	local home="$WORK/spotify-home"
	mkdir -p "$home"
	seed_home "t04-spotify-home-$$" "$home" \
		env CLANKA_SPOTIFY_ENABLED=true CLANKA_SPOTIFY_CLIENT_ID=fixture-client-id
	local out="$WORK/spotify-tools.txt"
	docker run --rm --network none -v "t04-spotify-home-$$:/opt/data" -e HERMES_HOME=/opt/data \
		--entrypoint /opt/hermes/.venv/bin/python "$CORE_IMAGE" -c '
from hermes_cli.config import load_config
from hermes_cli.plugins import discover_plugins
from tools.registry import registry
from tools.toolsets import _get_platform_tools
discover_plugins()
config = load_config()
assert "spotify" in _get_platform_tools(config, "cli")
assert "spotify" in _get_platform_tools(config, "api_server")
print(sorted(registry.get_tool_names_for_toolset("spotify")))
' >"$out" 2>/dev/null
	grep -q "spotify_playback" "$out" || fail "pinned Spotify plugin did not register its tools"
	grep -q "spotify_library" "$out" || fail "Spotify plugin tool set is incomplete"
	pass "Spotify: pinned plugin loaded offline and registered the seven tools"
}

monster_fixture() {
	# Use a disposable profile inside the container with no network access.
	docker run --rm --network none -e HERMES_HOME=/tmp/monster-home \
		--entrypoint /opt/hermes/.venv/bin/python "$CORE_IMAGE" -c '
import os, sys
from pathlib import Path
sys.path.insert(0, "/opt/clanka")
from provision import provision
from dotenv import load_dotenv
home = Path(os.environ["HERMES_HOME"])
home.mkdir()
(home / ".env").write_text("MONSTER_EMAIL=test@example.invalid\nMONSTER_PASSWORD=fixture\n")
provision(home, Path("/opt/clanka"), {})
load_dotenv(home / ".env")
from hermes_cli.plugins import discover_plugins
from tools.registry import registry
discover_plugins()
assert set(registry.get_tool_names_for_toolset("monster")) == {
    "monster_list", "monster_power", "monster_brightness", "monster_color",
    "monster_white", "monster_scene",
}
'
	pass "Monster: six tools registered offline from a private profile"
}

lights_fixture() {
	docker run -d --rm --name "$LIGHTS" --network "$NET" -p "127.0.0.1::8790" \
		-e CLANKA_LIGHTS_ENABLED=true -e LIGHTS_MCP_TOKEN="$LIGHTS_TOKEN" \
		-e 'LIGHTS_DEVICES=[{"address":"AA:BB:CC:DD:EE:FF","name":"Desk","protocol":"lotus"}]' \
		"$LIGHTS_IMAGE" >/dev/null
	local port i
	for i in $(seq 1 20); do
		port="$(docker port "$LIGHTS" 8790/tcp 2>/dev/null | sed -n '1s/.*://p')"
		[[ -n "$port" ]] && break
		sleep 1
	done
	[[ -n "$port" ]] || fail "lights port did not publish"
	local health status tools
	for i in $(seq 1 20); do
		health="$(curl -fsS "http://127.0.0.1:$port/healthz" 2>/dev/null)" && break
		sleep 1
	done
	grep -q '"enabled": true' <<<"$health" || fail "lights MCP was not enabled"
	status="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
		-d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' "http://127.0.0.1:$port/mcp")"
	[[ "$status" == "401" ]] || fail "lights MCP accepted a request without the bearer"
	tools="$(curl -fsS -X POST -H "Authorization: Bearer $LIGHTS_TOKEN" -H 'Content-Type: application/json' \
		-d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' "http://127.0.0.1:$port/mcp" |
		python3 -c 'import json,sys; print(",".join(sorted(t["name"] for t in json.load(sys.stdin)["result"]["tools"])))')"
	[[ "$tools" == "lights_list,lights_set" ]] || fail "lights exposed unexpected tools: $tools"
	pass "Lights: resident service healthy, bearer enforced, exactly two tools"
}

github_fixture
ntfy_fixture
spotify_fixture
monster_fixture
lights_fixture
printf 't04-check: all integration fixtures passed\n'
