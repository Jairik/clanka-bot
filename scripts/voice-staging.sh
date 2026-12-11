#!/usr/bin/env bash
# Switch the audio owner between the staged voice bridge and the legacy assistant.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
legacy=(docker compose -f docker-compose.yml)
stage=("${legacy[@]}" -f docker-compose.voice.yml)
timeout="${DEPLOY_HEALTH_TIMEOUT:-180}"

die() {
	printf 'voice-staging: %s\n' "$*" >&2
	exit 1
}

running() {
	docker ps --quiet --filter "label=com.docker.compose.service=$1"
}

require_stopped() {
	local owners
	owners="$(running "$1")" || die "cannot inspect running $1 containers"
	[[ -z "$owners" ]] || die "$1 is still running"
}

stop_stage() {
	"${stage[@]}" stop voice
	require_stopped voice
	if [[ -n "$(running lights)" ]]; then
		"${stage[@]}" --profile lights stop lights
	fi
	require_stopped lights
}

restore_legacy() {
	stop_stage
	"${legacy[@]}" start --wait --wait-timeout "$timeout" assistant
}

case "${1:-}" in
ps | status)
	exec "${stage[@]}" ps "${@:2}"
	;;
logs)
	exec "${stage[@]}" logs --no-color -f "${@:2}"
	;;
up | down)
	[[ "$#" -eq 1 ]] || die 'up and down take no arguments'
	;;
*)
	die 'usage: scripts/voice-staging.sh up|down|ps|logs'
	;;
esac

# Share the deployment lock for the checkout performing the switch.
exec 8>"$(git rev-parse --git-path deploy.lock)"
flock 8

if [[ "$1" == down ]]; then
	restore_legacy
	exit 0
fi

services="$("${stage[@]}" config --services)" || die 'cannot resolve staging services'
grep -qx voice <<<"$services" || die 'voice is missing from the staging services'
if grep -qx assistant <<<"$services"; then
	die 'the staging services also select the legacy assistant'
fi

host_voice="$(running voice)" || die 'cannot inspect running voice containers'
project_voice="$("${stage[@]}" ps --status running -q voice)" || die 'cannot inspect the staging project'
if [[ -n "$host_voice" && ( -z "$project_voice" || "$host_voice" == *$'\n'* ) ]]; then
	die 'an audio owner named voice is already running outside this stage'
fi

# Resolve images and confirm they are local before interrupting legacy audio.
services_to_start=(core voice web-search)
if grep -qx lights <<<"$services"; then
	host_lights="$(running lights)" || die 'cannot inspect running lights containers'
	project_lights="$("${stage[@]}" ps --status running -q lights)" || die 'cannot inspect staged lights'
	if [[ -n "$host_lights" && ( -z "$project_lights" || "$host_lights" == *$'\n'* ) ]]; then
		die 'a lights service is already running outside this stage'
	fi
	services_to_start+=(lights)
fi
images="$("${stage[@]}" config --images "${services_to_start[@]}" wakeword stt tts)" || die 'cannot resolve staging images'
while IFS= read -r image; do
	docker image inspect "$image" >/dev/null 2>&1 || die "stage image missing: $image"
done <<<"$images"

previous="$("${legacy[@]}" ps --status running -q assistant)" || die 'cannot inspect the legacy project'
if [[ -n "$previous" ]]; then
	"${legacy[@]}" stop assistant
fi
require_stopped assistant

if ! "${stage[@]}" up -d --no-build --wait --wait-timeout "$timeout" "${services_to_start[@]}"; then
	stop_stage
	if [[ -n "$previous" ]]; then
		"${legacy[@]}" start --wait --wait-timeout "$timeout" assistant
	fi
	die 'staged voice failed to become healthy'
fi

if ! legacy_owners="$(running assistant)" || [[ -n "$legacy_owners" ]]; then
	stop_stage
	die 'could not confirm the legacy assistant stayed stopped'
fi
