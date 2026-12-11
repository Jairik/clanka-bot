#!/usr/bin/env bash
# Rehearse the audio-owner transitions without Docker, Pulse, or a live project.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
fixture="$(mktemp -d)"
trap 'rm -rf "$fixture"' EXIT
mkdir -p "$fixture/bin" "$fixture/scripts" "$fixture/state"
git -C "$fixture" init --quiet
cp "$root/scripts/voice-staging.sh" "$fixture/scripts/"
export VOICE_STAGE_FIXTURE="$fixture/state"
export PATH="$fixture/bin:$PATH"

cat > "$fixture/bin/docker" <<'STUB'
#!/usr/bin/env bash
# Model both Compose projects and reject any overlap in the fixture itself.
set -euo pipefail
state="$VOICE_STAGE_FIXTURE"
cmd="$1"
shift
case "$cmd" in
ps)
	filter="${!#}"
	service="${filter##*=}"
	if [[ "$service" == voice && -f "$state/foreign-voice" ]]; then printf '%s\n' outside; fi
	if [[ -f "$state/$service" ]]; then printf '%s\n' "$service"; fi
	;;
image)
	[[ ! -f "$state/missing-image" ]]
	;;
compose)
	while [[ "$1" == -f || "$1" == --profile ]]; do shift 2; done
	cmd="$1"
	shift
	case "$cmd" in
	config)
		case "$1" in
		--services)
			printf '%s\n' core voice web-search
			if [[ -f "$state/lights-profile" ]]; then printf '%s\n' lights; fi
			;;
		--images) printf '%s\n' clanka/voice:fixture ;;
		*) exit 2 ;;
		esac
		;;
	ps)
		service="${!#}"
		if [[ -f "$state/$service" ]]; then printf '%s\n' "$service"; fi
		;;
	stop)
		if [[ "$1" == assistant && -f "$state/refuse-stop" ]]; then exit 1; fi
		rm -f "$state/$1"
		;;
	up)
		[[ ! -f "$state/assistant" ]]
		: > "$state/voice"
		if [[ " ${*} " == *' lights '* ]]; then : > "$state/lights"; fi
		[[ ! -f "$state/fail-health" ]]
		;;
	start)
		[[ ! -f "$state/voice" && ! -f "$state/lights" && "${!#}" == assistant ]]
		: > "$state/assistant"
		;;
	*) exit 2 ;;
	esac
	;;
*) exit 2 ;;
esac
STUB
chmod +x "$fixture/bin/docker"

stage() { bash "$fixture/scripts/voice-staging.sh" "$@"; }
expect_failed_start() {
	if stage up > "$fixture/output" 2>&1; then
		printf 'staging unexpectedly passed\n' >&2
		exit 1
	fi
	[[ -f "$VOICE_STAGE_FIXTURE/assistant" && ! -f "$VOICE_STAGE_FIXTURE/voice" ]]
}

: > "$VOICE_STAGE_FIXTURE/assistant"
stage up
[[ -f "$VOICE_STAGE_FIXTURE/voice" && ! -f "$VOICE_STAGE_FIXTURE/assistant" ]]
stage down
[[ -f "$VOICE_STAGE_FIXTURE/assistant" && ! -f "$VOICE_STAGE_FIXTURE/voice" ]]

for failure in foreign-voice missing-image refuse-stop fail-health; do
	: > "$VOICE_STAGE_FIXTURE/$failure"
	expect_failed_start
	rm "$VOICE_STAGE_FIXTURE/$failure"
done

: > "$VOICE_STAGE_FIXTURE/lights-profile"
stage up
[[ -f "$VOICE_STAGE_FIXTURE/lights" && ! -f "$VOICE_STAGE_FIXTURE/assistant" ]]
stage down
[[ -f "$VOICE_STAGE_FIXTURE/assistant" && ! -f "$VOICE_STAGE_FIXTURE/lights" ]]

printf 'Voice staging handoff, rollback, and failure checks passed\n'
