#!/usr/bin/env bash
# T-05 access and isolation fixtures. Requires Docker and the local core image:
#
#   docker compose build core
#   bash scripts/tests/t05_access_test.sh
#
# The real Compose file is resolved into a disposable project with synthetic
# credentials, fresh volumes, random loopback ports and no Pi, tailnet, model
# provider, SearXNG, integration or real credential. Every result is redacted.
# This is intentionally not part of `make test`: it builds and starts the
# production image, so `make t05-test` owns that cost.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE="${CORE_IMAGE:-clanka/core:dev}"
PROJECT="t05-access-$$"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/t05-access.XXXXXX")"
LEGACY_NET="t05-legacy-net-$$"
LEGACY="t05-legacy-$$"
COMPOSE=()

API_KEY="t05-api-key-$$"
PROVIDER_KEY="t05-provider-key-$$"
WEB_USER="owner"
WEB_PASS="t05-webapp-pass-$$"
WEB_SECRET="t05-webapp-secret-$$"
PUBLIC_URL="https://pi.example.ts.net:8443"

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

cleanup() {
	docker rm -f "$LEGACY" >/dev/null 2>&1 || true
	docker network rm "$LEGACY_NET" >/dev/null 2>&1 || true
	"${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
	rm -rf "$WORK"
}
trap cleanup EXIT

fail() {
	printf 't05-check: FAIL: %s\n' "$*" >&2
	exit 1
}

pass() { printf 't05-check: %s\n' "$*"; }

# Keep the shell's real environment out of the test project.
unset CLANKA_CORE_API_KEY OPENCODE_GO_API_KEY VOICE_MCP_TOKEN LIGHTS_MCP_TOKEN \
	CLANKA_GITHUB_MCP_ENABLED CLANKA_GITHUB_MCP_TOKEN CLANKA_LIGHTS_ENABLED \
	CLANKA_SPOTIFY_ENABLED CLANKA_SPOTIFY_CLIENT_ID CLANKA_SPOTIFY_REDIRECT_URI \
	CLANKA_SPOTIFY_DEVICE_NAME CLANKA_NTFY_ENABLED CLANKA_NTFY_TOPIC \
	CLANKA_NTFY_SERVER_URL CLANKA_NTFY_TOKEN CLANKA_NTFY_PUBLISH_TOPIC \
	CLANKA_NTFY_ALLOWED_USERS CLANKA_NTFY_HOME_CHANNEL CLANKA_NTFY_MARKDOWN \
	CLANKA_CORE_WEBAPP_USERNAME CLANKA_CORE_WEBAPP_PASSWORD \
	CLANKA_CORE_WEBAPP_SECRET CLANKA_CORE_WEBAPP_PUBLIC_URL \
	CLANKA_CORE_API_PORT CLANKA_CORE_WEBAPP_PORT COMPOSE_PROFILES TZ \
	SPOTIFY_DEVICE_NAME FIRECRAWL_POSTGRES_PASSWORD 2>/dev/null || true

# Shell variables win over --env-file; pin the image reference explicitly.
export GIT_SHA=dev CLANKA_TAG_CORE=dev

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
FIRECRAWL_POSTGRES_PASSWORD=t05-firecrawl-postgres-pass-$$
EOF

COMPOSE=(docker compose --project-name "$PROJECT" --project-directory "$ROOT" \
	--env-file "$WORK/compose.env" -f "$ROOT/docker-compose.yml")

docker image inspect "$IMAGE" >/dev/null 2>&1 ||
	fail "missing $IMAGE; run: make t05-test"

# 1. Effective resolved Compose, not a hand-written approximation.
"${COMPOSE[@]}" config --format json >"$WORK/config.json" 2>"$WORK/config.err" || {
	cat "$WORK/config.err" >&2
	fail "docker compose config failed"
}
python3 - "$WORK/config.json" <<'PY' || fail "resolved Compose violates the core policy"
import json, sys
resolved = json.load(open(sys.argv[1]))
config = resolved["services"]["core"]
for name in ("core-search", "core-extract", "core-voice", "core-lights"):
    assert resolved["networks"][name]["internal"] is True, name
assert not resolved["networks"]["core-egress"].get("internal")
volumes = config["volumes"]
assert {v["type"] for v in volumes} == {"volume"}, volumes
assert {v["source"] for v in volumes} == {"hermes-home", "hermes-workspace"}
assert {v["target"] for v in volumes} == {"/opt/data", "/workspace"}
assert {p["target"] for p in config["ports"]} == {8642, 9120}
assert all(p["host_ip"] == "127.0.0.1" for p in config["ports"])
assert set(config["networks"]) == {"core-egress", "core-search", "core-extract", "core-voice", "core-lights"}
assert config["security_opt"] == ["no-new-privileges:true"]
assert config["cap_drop"] == ["ALL"]
assert not config.get("cap_add") and not config.get("privileged")
assert config["user"] == "10000:10000"
assert config["read_only"] is True and config["init"] is True
assert config["pids_limit"] == 256
assert not config.get("network_mode") and not config.get("devices")
PY
pass "resolved Compose: two named volumes, five private networks, loopback ports, unprivileged read-only core"

# 2. Start the pinned image exactly as Compose resolves it.
"${COMPOSE[@]}" up -d --no-build core >"$WORK/up.log" 2>&1 || {
	tail -n 40 "$WORK/up.log" >&2
	fail "docker compose up core failed"
}
CID="$("${COMPOSE[@]}" ps -q core)"
[[ -n "$CID" ]] || fail "core container was not created"

healthy=0
for _ in $(seq 1 90); do
	if curl -fsS --max-time 2 "http://127.0.0.1:$API_PORT/health" >/dev/null 2>&1; then
		healthy=1
		break
	fi
	docker inspect -f '{{.State.Running}}' "$CID" 2>/dev/null | grep -qx true || break
	sleep 2
done
[[ "$healthy" == 1 ]] || {
	docker logs --tail 60 "$CID" >&2 || true
	fail "core did not become healthy"
}

# The Webapp starts after the gateway health endpoint; wait for its status
# surface so a slow first boot is not reported as an auth failure.
web_ready=0
for _ in $(seq 1 60); do
	if curl -fsS --max-time 2 "http://127.0.0.1:$WEB_PORT/api/status" >/dev/null 2>&1; then
		web_ready=1
		break
	fi
	sleep 1
done
[[ "$web_ready" == 1 ]] || {
	docker logs --tail 60 "$CID" >&2 || true
	fail "Webapp did not become ready"
}

# 3. Inspect the running container, not just the Compose input.
docker inspect "$CID" >"$WORK/inspect.json"
python3 - "$PROJECT" "$WORK/inspect.json" <<'PY' || fail "running core violates the container policy"
import json, sys
project, path = sys.argv[1], sys.argv[2]
data = json.load(open(path))[0]
mounts = data["Mounts"]
assert len(mounts) == 2, mounts
assert {m["Destination"] for m in mounts} == {"/opt/data", "/workspace"}
assert all(m["Type"] == "volume" for m in mounts)
assert all(m["Name"].startswith(project + "_") for m in mounts)
host = data["HostConfig"]
assert host["Privileged"] is False
assert host["CapDrop"] == ["ALL"] and not host.get("CapAdd")
assert any("no-new-privileges" in opt for opt in host["SecurityOpt"])
assert host["ReadonlyRootfs"] is True
assert host["PidMode"] == "" and host["IpcMode"] in ("", "private")
assert host["UTSMode"] == "" and host.get("Devices") in (None, [])
assert host.get("VolumesFrom") in (None, [])
for bind in host.get("Binds") or []:
    assert bind.split(":", 1)[0].startswith(project + "_"), bind
bindings = host["PortBindings"]
assert set(bindings) == {"8642/tcp", "9120/tcp"}, bindings
for target in bindings.values():
    assert len(target) == 1
    assert target[0]["HostIp"] == "127.0.0.1"
    assert int(target[0]["HostPort"]) > 0
networks = set(data["NetworkSettings"]["Networks"])
expected = {f"{project}_{name}" for name in ("core-egress", "core-search", "core-extract", "core-voice", "core-lights")}
assert networks == expected, networks
PY
pass "running core: only the two named volumes, five core networks and loopback bindings"

[[ "$(docker exec "$CID" id -u)" == "10000" ]] || fail "core is not running as uid 10000"
[[ "$(docker exec "$CID" sh -c 'awk "/^NoNewPrivs:/ {print \$2}" /proc/self/status')" == "1" ]] ||
	fail "core does not have no-new-privileges"
if docker exec "$CID" sh -c '
	for path in /var/run/docker.sock /run/dbus/system_bus_socket /run/pulse /pulse-cookie /exports; do
		if [ -e "$path" ]; then exit 1; fi
	done
	exit 0
'; then
	pass "runtime: no Docker socket, system bus, Pulse socket or host export path"
else
	fail "core has a disallowed host path"
fi
docker exec "$CID" sh -c 'test -d /opt/data && test -d /workspace' ||
	fail "core is missing its home or workspace volume"
docker exec "$CID" sh -c 'test "$HERMES_WRITE_SAFE_ROOT" = /workspace:/opt/data/SOUL.md:/opt/data/memories:/opt/data/skills && test "$HERMES_DASHBOARD_FILES_ROOT" = /workspace' ||
	fail "the write-safe or Webapp file root is not the workspace and durable home"
docker exec "$CID" sh -c 'test "$FIRECRAWL_API_URL" = http://firecrawl-api:3002' ||
	fail "the extract backend URL is not the private firecrawl-api service"

# 4. Provider, search and integration boundary from the durable home.
docker exec -i "$CID" /opt/hermes/.venv/bin/python - <<'PY' || fail "core config violates the provider/search boundary"
from ruamel.yaml import YAML
config = YAML(typ="safe").load(open("/opt/data/config.yaml"))
assert config["model"]["provider"] == "opencode-go"
assert config["model"]["default"] == "deepseek-v4.1-flash"
assert config["fallback_providers"] == []
for task, settings in config["auxiliary"].items():
    assert settings.get("provider") == "opencode-go", task
assert config["web"]["search_backend"] == "searxng"
assert config["web"]["extract_backend"] == "firecrawl"
assert config["web"]["keyless_fallback"] is False
assert config["web"]["keyless_rescue"] is False
assert config["terminal"]["cwd"] == "/workspace"
assert config["webapp"]["public_url"] == "https://pi.example.ts.net:8443"
assert "mcp_servers" not in config and "platforms" not in config
PY
pass "provider/search: OpenCode Go only, SearXNG search with local Firecrawl extract, no fallback, no integration registered"

mode="$(docker exec "$CID" stat -c '%a %u:%g' /opt/data/.env)"
[[ "$mode" == "600 10000:10000" ]] || fail "durable .env mode/owner is $mode"
keys="$(docker exec "$CID" sh -c 'sed "s/=.*//" /opt/data/.env' | sort)"
expected=$'API_SERVER_KEY\nOPENCODE_GO_API_KEY'
[[ "$keys" == "$expected" ]] || fail "durable .env has unexpected keys: $keys"
pass "credentials: durable .env is 0600 hermes-owned with only the core API and provider keys"

docker exec "$CID" env | cut -d= -f1 | sort >"$WORK/env.keys"
for key in OPENROUTER_API_KEY GITHUB_TOKEN GITHUB_NOTIFICATIONS_TOKEN \
	SPOTIFY_CLIENT_ID SPOTIFY_REDIRECT_URI NTFY_TOPIC NTFY_TOKEN MONSTER_EMAIL \
	MONSTER_PASSWORD PULSE_SERVER PULSE_COOKIE DOCKER_HOST SSH_AUTH_SOCK \
	HERMES_RUNTIME_TOKEN HERMES_LOCAL_API_KEY ASSISTANT_DATA_DIR; do
	if grep -qxF -- "$key" "$WORK/env.keys"; then
		fail "core inherited the legacy credential name $key"
	fi
done
pass "runtime env: no legacy assistant, provider, ntfy, Spotify, Monster or Pulse credential names"

# 5. Separate Webapp and API authentication.
http_status() { curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "$@" || true; }

[[ "$(http_status "http://127.0.0.1:$API_PORT/health")" == "200" ]] ||
	fail "API health is not 200"
[[ "$(http_status "http://127.0.0.1:$API_PORT/v1/models")" == "401" ]] ||
	fail "API model discovery accepted a request without the bearer"
[[ "$(http_status -H "Authorization: Bearer $API_KEY" "http://127.0.0.1:$API_PORT/v1/models")" == "200" ]] ||
	fail "API model discovery rejected the core bearer"
[[ "$(http_status -u "$WEB_USER:$WEB_PASS" "http://127.0.0.1:$API_PORT/v1/models")" == "401" ]] ||
	fail "Webapp credentials were accepted by the API"
status_json="$(curl -fsS --max-time 5 "http://127.0.0.1:$WEB_PORT/api/status")"
python3 - "$status_json" <<'PY' || fail "Webapp auth status is not fail-closed"
import json, sys
status = json.loads(sys.argv[1])
assert status["auth_required"] is True, status
assert "basic" in status["auth_providers"], status
PY
body="$(curl -sSL --max-time 5 "http://127.0.0.1:$WEB_PORT/")"
grep -qi 'sign in' <<<"$body" || fail "Webapp did not present its sign-in form"
if grep -qF "$API_KEY" <<<"$body"; then
	fail "the API bearer leaked into the Webapp HTML"
fi
bearer_body="$(curl -sSL --max-time 5 -H "Authorization: Bearer $API_KEY" "http://127.0.0.1:$WEB_PORT/")"
grep -qi 'sign in' <<<"$bearer_body" ||
	fail "an API bearer bypassed the Webapp sign-in"
pass "auth: API 401/200 by bearer, Webapp credentials refused by the API, bearer does not bypass Webapp sign-in"

# 6. The core must not reach a service on an unrelated private network.
docker network create "$LEGACY_NET" >/dev/null
docker run -d --rm --name "$LEGACY" --network "$LEGACY_NET" --network-alias legacy \
	python:3.12-alpine python -m http.server 8097 >/dev/null
sleep 2
docker run --rm --network "$LEGACY_NET" python:3.12-alpine \
	python -c "import urllib.request; urllib.request.urlopen('http://legacy:8097/', timeout=3)" >/dev/null ||
	fail "the unrelated legacy fixture is not reachable on its own network"
if docker exec "$CID" python -c \
	"import urllib.request; urllib.request.urlopen('http://legacy:8097/', timeout=3)" >/dev/null 2>&1; then
	fail "core reached a service on an unrelated Docker network"
fi
pass "network denial: core cannot reach a service on an unrelated private network"

printf 't05-check: all access and isolation fixtures passed\n'
