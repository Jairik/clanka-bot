#!/usr/bin/env bash
# Local T-02 contract check: real pinned Hermes image, disposable Compose
# project/home/volumes/ports, synthetic provider and TTS fixtures. There is no
# host Pulse socket, microphone or speaker mount. No tailnet, no Pi, no hardware
# proof.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
PROJECT="voice-t02-synthesis-$(date +%s)-$$"
export E2E_IMAGE_TAG="$PROJECT"
KEY="${E2E_CORE_KEY:-t02-e2e-api-key-0123456789abcdef}"
TOKEN="${E2E_VOICE_TOKEN:-t02-e2e-voice-token-0123456789}"
LOGS="$HERE/logs"
COMPOSE=(docker compose -p "$PROJECT" --project-directory "$HERE" -f "$HERE/docker-compose.yml")

pick_port() {
	python3 - <<'PY'
import socket
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
print(sock.getsockname()[1])
sock.close()
PY
}

API_PORT="${E2E_API_PORT:-$(pick_port)}"
MCP_PORT="${E2E_MCP_PORT:-$(pick_port)}"
TTS_PORT="${E2E_TTS_PORT:-$(pick_port)}"
BASE="http://127.0.0.1:$API_PORT"
MCP_URL="http://127.0.0.1:$MCP_PORT"

cleanup() {
	"${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
	docker image rm "clanka/voice:$E2E_IMAGE_TAG" "clanka/core:$E2E_IMAGE_TAG" >/dev/null 2>&1 || true
}
trap cleanup EXIT

mkdir -p "$LOGS"
chmod 0777 "$LOGS"
: >"$LOGS/provider.jsonl"
: >"$LOGS/tts.jsonl"

echo "== build pinned core and voice images =="
"${COMPOSE[@]}" build voice core >/dev/null

echo "== start disposable project $PROJECT (api $API_PORT, mcp $MCP_PORT, tts $TTS_PORT) =="
E2E_API_PORT="$API_PORT" E2E_MCP_PORT="$MCP_PORT" E2E_TTS_PORT="$TTS_PORT" \
	E2E_CORE_KEY="$KEY" E2E_VOICE_TOKEN="$TOKEN" \
	"${COMPOSE[@]}" up -d >/dev/null

ready=""
for _ in $(seq 1 90); do
	if curl -fsS "$BASE/health" >/dev/null 2>&1 && curl -fsS "$MCP_URL/healthz" >/dev/null 2>&1; then
		ready="yes"
		break
	fi
	sleep 2
done
if [ -z "$ready" ]; then
	echo "FAIL: pinned runtime did not become ready" >&2
	"${COMPOSE[@]}" ps >&2 || true
	"${COMPOSE[@]}" logs --tail=80 core voice >&2 || true
	exit 1
fi

echo "== session, stream, cancellation, overlap and restart checks against the real pin =="
T02_HERMES_URL="$BASE" T02_HERMES_KEY="$KEY" \
	T02_E2E_PROJECT="$PROJECT" \
	T02_TTS_ADDR="127.0.0.1:$TTS_PORT" \
	T02_MCP_URL="$MCP_URL" T02_MCP_TOKEN="$TOKEN" \
	go -C "$ROOT" test -tags integration -count=1 -timeout 420s -run 'Test' -v ./tests/integration

echo "== one-shot cron job through the speaker MCP =="
# Create the job with the native scheduler so it carries its own toolset.
job_id="$("${COMPOSE[@]}" exec -T core /opt/hermes/.venv/bin/python - <<'PY'
# Set the same job-level toolset and delivery target used by a voice reminder.
from cron.jobs import create_job

job = create_job(
    prompt="SPEAK_REMINDER: call speak exactly once for the fixture reminder.",
    schedule="1h", name="speaker fixture", repeat=1,
    deliver="local", enabled_toolsets=["mcp-voice"],
)
print(job["id"])
PY
)"
curl -fsS -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
	-d '{}' "$BASE/api/jobs/$job_id/run" >/dev/null
status=""
for _ in $(seq 1 45); do
	job="$(curl -fsS -H "Authorization: Bearer $KEY" "$BASE/api/jobs/$job_id")"
	status="$(python3 -c 'import json, sys; print(json.load(sys.stdin)["job"].get("last_status") or "")' <<<"$job")"
	if [[ "$status" == ok ]]; then break; fi
	sleep 2
done
[[ "$status" == ok ]] || { echo 'FAIL: cron did not complete successfully' >&2; exit 1; }
"${COMPOSE[@]}" exec -T core sh -c 'find /opt/data/cron/output -type f | grep -q .'

echo "== sanitized fixture summary =="
python3 - "$LOGS/provider.jsonl" "$LOGS/tts.jsonl" <<'PY'
# Check the speaker was called exactly once without returning transcript content.
import json
import sys

entries = [json.loads(line) for line in open(sys.argv[1], encoding="utf-8") if line.strip()]
ended = [entry for entry in entries if entry.get("event") == "stream_end"]
requests = [entry for entry in entries if entry.get("path")]
slow_requests = [entry for entry in requests if entry.get("marker") == "SLOW_STREAM"]
if not slow_requests:
    raise SystemExit("FAIL: the overlap check never reached the synthetic provider")
slow = [entry for entry in ended if entry.get("marker") == "SLOW_STREAM"]
tts = [json.loads(line) for line in open(sys.argv[2], encoding="utf-8") if line.strip()]
synthesized = [entry for entry in tts if entry.get("event") == "synthesize"]
if not synthesized:
    raise SystemExit("FAIL: no completed sentence reached the TTS fixture")
if sum(bool(entry.get("cron_reminder")) for entry in synthesized) != 1:
    raise SystemExit("FAIL: the native cron reminder did not speak exactly once")
print(
    f"provider requests: {len(requests)}; streams ended: {len(ended)}; "
    f"SLOW_STREAM requests: {len(slow_requests)}; "
    + (
        f"SLOW_STREAM upstream ended: sent={slow[-1]['sent']} ok={slow[-1]['ok']} "
        f"duration={slow[-1]['duration']}s (run status is the cancellation proof)"
        if slow
        else "SLOW_STREAM upstream still draining at test exit (run status is the cancellation proof)"
    )
)
print(f"tts synthesize requests: {len(synthesized)}; chars={[e['chars'] for e in synthesized]}")
PY

echo "PASS: pinned session, cancellation, overlap, restart recovery, and cron speaker checks"
