#!/usr/bin/env bash
# One poll of main, shared by the systemd timer: if origin/main has not
# deployed successfully and CI allows it, hand over to scripts/deploy.sh.
# A checkout on another branch, or with local commits ahead of origin/main, is
# left alone: deploy.sh builds the branch that is checked out.
#
# The CI gate is what coalesces a burst of merges: CI cancels a superseded run,
# so only the newest tip goes green. DEPLOY_WATCH_MIN_AGE adds an optional
# settle window on top (off by default) for when the Pi has to build itself.
#
# The deploy waits while an audio owner reports it is busy (GET /busy: music
# playing, a reply being spoken, an alarm ringing), up to DEPLOY_WATCH_MAX_DEFER
# minutes past the settle window, so a restart does not cut a song in half.
# Unset, the probe tries the T-02 voice bridge first and falls back to the
# legacy Assistant only when the voice probe is unreachable.
#
#   scripts/deploy-watch.sh              deploy origin/main when it moves
#   scripts/deploy-watch.sh --dry-run    report what would happen, change nothing
#   scripts/deploy-watch.sh --force      deploy origin/main even if already deployed
#
# The deployed SHA ledger advances only after health and smoke checks pass.
#
# The watcher records successful deploys via deploy.sh; it only fetches and reads.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# The shared Compose-compatible .env parser, so a port set only in $ROOT/.env
# is read exactly as `docker compose` reads it.
[[ -f "$SCRIPT_DIR/lib/dotenv.sh" ]] ||
	{ printf 'deploy-watch: error: missing %s\n' "$SCRIPT_DIR/lib/dotenv.sh" >&2; exit 1; }
# shellcheck source=scripts/lib/dotenv.sh
. "$SCRIPT_DIR/lib/dotenv.sh"

LOCK_FILE="${DEPLOY_WATCH_LOCK:-/tmp/clanka-deploy-watch.lock}"
API="${DEPLOY_WATCH_API:-https://api.github.com}"
REPO="${DEPLOY_WATCH_REPO:-Jairik/clanka-bot}"
CI_ENABLED="${DEPLOY_WATCH_CI:-1}"
# A commit has to be this old before it is deployed. Off by default: CI
# cancels a superseded run and the gate waits for green, so a burst of merges
# already coalesces into one deploy, and a deploy is a pull that restarts only
# changed services. It was 15 when the Pi rebuilt every image itself; raise it
# again if the Pi has to build (see docs/auto-deploy.md "Build load").
SETTLE_MINUTES="${DEPLOY_WATCH_MIN_AGE:-0}"
# The busy probe. An explicit DEPLOY_WATCH_BUSY_URL wins; an explicit empty
# value disables the wait. When it is unset, probe a running voice container's
# container-loopback /busy listener via `docker exec` first (voice stays on
# internal-only networks with no host ports) and fall back to the legacy
# Assistant only if no running voice container answers. The ports come from the
# process environment, or $ROOT/.env when unset there, like Compose.
BUSY_URL="${DEPLOY_WATCH_BUSY_URL-}"
BUSY_URL_EXPLICIT=0
if [[ -n "${DEPLOY_WATCH_BUSY_URL+x}" ]]; then
	BUSY_URL_EXPLICIT=1
fi
if [[ -n "${CLANKA_VOICE_BUSY_PORT+x}" ]]; then
	VOICE_BUSY_PORT="${CLANKA_VOICE_BUSY_PORT:-8789}"
else
	VOICE_BUSY_PORT="$(dotenv_value "$ROOT/.env" CLANKA_VOICE_BUSY_PORT)"
	VOICE_BUSY_PORT="${VOICE_BUSY_PORT:-8789}"
fi
if [[ -n "${ASSISTANT_HTTP_PORT+x}" ]]; then
	ASSISTANT_HTTP_PORT="${ASSISTANT_HTTP_PORT:-8080}"
else
	ASSISTANT_HTTP_PORT="$(dotenv_value "$ROOT/.env" ASSISTANT_HTTP_PORT)"
	ASSISTANT_HTTP_PORT="${ASSISTANT_HTTP_PORT:-8080}"
fi
VOICE_BUSY_URL="http://127.0.0.1:${VOICE_BUSY_PORT}/busy"
LEGACY_BUSY_URL="http://127.0.0.1:${ASSISTANT_HTTP_PORT}/busy"
# Minutes past the settle window a busy Assistant may hold a deploy back, so
# music left on all day cannot stall deploys forever.
MAX_DEFER_MINUTES="${DEPLOY_WATCH_MAX_DEFER:-120}"

log() { printf 'deploy-watch: %s\n' "$*"; }
warn() { printf 'deploy-watch: warning: %s\n' "$*" >&2; }
die() {
	printf 'deploy-watch: error: %s\n' "$*" >&2
	exit 1
}

usage() {
	cat <<'EOF'
Usage: scripts/deploy-watch.sh [--dry-run] [--force]

Poll origin/main once. When this commit has not deployed successfully and the
CI gate allows it, run scripts/deploy.sh for that exact SHA. A checkout on
another branch, or one with local commits ahead
of origin/main, is left alone without touching Docker. Safe to run from a
systemd timer: one run at a time, and it exits 0 whenever there is nothing to
do.

Flags:
  --dry-run   do every check, log what would happen, never run deploy.sh
  --force     deploy even when origin/main is already deployed, and ignore the
              settle window and the busy wait

Environment:
  DEPLOY_WATCH_CI        0 disables the CI gate (default: enabled)
  DEPLOY_WATCH_API       GitHub API base (default: https://api.github.com)
  DEPLOY_WATCH_REPO      owner/name to query (default: Jairik/clanka-bot)
  DEPLOY_WATCH_LOCK      lock file (default: /tmp/clanka-deploy-watch.lock)
  DEPLOY_WATCH_MIN_AGE   minutes a commit must have been on main before it is
                         deployed, so a burst of merges coalesces into one
                         deploy (default: 0, off)
  DEPLOY_WATCH_BUSY_URL  the busy probe (default: unset, which probes a running
                         voice container's loopback 127.0.0.1:${CLANKA_VOICE_BUSY_PORT:-8789}/busy
                         via docker exec and falls back to the legacy assistant at
                         127.0.0.1:${ASSISTANT_HTTP_PORT:-8080}/busy only when
                         no running voice container answers; the ports come
                         from the environment or $ROOT/.env; an explicit empty
                         value disables the wait)
  DEPLOY_WATCH_MAX_DEFER minutes past the settle window that a busy Assistant
                         may hold a deploy back (default: 120)

The CI gate reads the public check-runs API, so no token is used or logged.
A pending or red main is never deployed. If the API cannot be reached (or
python3 is missing) the watcher warns and deploys anyway, so a network blip
cannot wedge the timer; the deployed SHA still prevents pointless rebuilds.
EOF
}

# Reads the check-runs payload on stdin and prints one word: pending, red,
# green, none or unknown. Order matters: an unfinished run outranks a failure
# from an earlier one.
CI_PARSER="$(
	cat <<'PY'
import json
import sys

RED = {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}

try:
    data = json.load(sys.stdin)
except Exception:
    print("unknown")
    sys.exit(0)

runs = data.get("check_runs") or []
if any(run.get("status") != "completed" for run in runs):
    print("pending")
elif any(run.get("conclusion") in RED for run in runs):
    print("red")
elif not runs or not data.get("total_count", len(runs)):
    print("none")
else:
    print("green")
PY
)"

# Print pending|red|green|none for a commit, or unknown when the answer cannot
# be had. Never fails the caller: the caller deploys on unknown.
ci_state() {
	local sha=$1 url body state
	if ! command -v python3 >/dev/null 2>&1; then
		warn "python3 is not installed; cannot read CI status"
		printf 'unknown\n'
		return 0
	fi
	url="$API/repos/$REPO/commits/$sha/check-runs?per_page=100"
	if ! body="$(curl -fsS --max-time 10 \
		-H 'Accept: application/vnd.github+json' \
		-H 'User-Agent: clanka-deploy-watch' \
		"$url" 2>&1)"; then
		body="${body%%$'\n'*}"
		warn "CI status request failed (${body:-network error}); this is not a CI failure"
		printf 'unknown\n'
		return 0
	fi
	state="$(printf '%s' "$body" | python3 -c "$CI_PARSER" 2>/dev/null || true)"
	case "$state" in
	pending | red | green | none) printf '%s\n' "$state" ;;
	*)
		warn "could not parse the CI status payload"
		printf 'unknown\n'
		;;
	esac
}

# Reads the /busy payload on stdin and prints "busy <reasons>", "idle" or
# "unknown".
BUSY_PARSER="$(
	cat <<'PY'
import json
import sys

try:
    data = json.load(sys.stdin)
except Exception:
    print("unknown")
    sys.exit(0)
if not isinstance(data, dict) or not isinstance(data.get("busy"), bool):
    print("unknown")
elif data["busy"]:
    reasons = [str(r) for r in data.get("reasons") or [] if str(r).isalnum()]
    print("busy " + (",".join(reasons) or "activity"))
else:
    print("idle")
PY
)"

# Print "busy <reasons>", "idle" or "unknown" for the active audio owner right
# now. An explicit URL is used alone; otherwise a running voice container is
# queried over its container-loopback listener via docker exec (keeping voice
# on internal-only networks with no host ports), and the legacy Assistant is
# tried only when no running voice container answers.
# Never fails the caller: unknown deploys, because an audio owner that does not
# answer is one a restart cannot interrupt (and may well fix).
busy_state() {
	local body state voice_cid
	if ! command -v python3 >/dev/null 2>&1; then
		printf 'unknown\n'
		return 0
	fi
	if [[ "$BUSY_URL_EXPLICIT" -eq 1 ]]; then
		[[ -n "$BUSY_URL" ]] || {
			printf 'unknown\n'
			return 0
		}
		if ! body="$(curl -fsS --max-time 5 "$BUSY_URL" 2>/dev/null)"; then
			printf 'unknown\n'
			return 0
		fi
		state="$(printf '%s' "$body" | python3 -c "$BUSY_PARSER" 2>/dev/null || true)"
		case "$state" in
		idle | busy\ *) printf '%s\n' "$state" ;;
		*) printf 'unknown\n' ;;
		esac
		return 0
	fi

	if command -v docker >/dev/null 2>&1; then
		voice_cid="$(docker compose ps --status running -q voice 2>/dev/null | head -n 1 || true)"
		if [[ -n "$voice_cid" ]]; then
			local probe_url="$VOICE_BUSY_URL" container_env="" container_addr="" env_line=""
			if container_env="$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$voice_cid" 2>/dev/null)"; then
				while IFS= read -r env_line; do
					case "$env_line" in
					VOICE_BUSY_ADDR=*)
						container_addr="${env_line#VOICE_BUSY_ADDR=}"
						;;
					esac
				done <<<"$container_env"
			fi
			if [[ -n "$container_addr" ]]; then
				probe_url="http://${container_addr}/busy"
			fi
			if body="$(docker exec "$voice_cid" wget -q -T 3 -O - "$probe_url" 2>/dev/null)"; then
				state="$(printf '%s' "$body" | python3 -c "$BUSY_PARSER" 2>/dev/null || true)"
				case "$state" in
				idle | busy\ *) printf '%s\n' "$state" ;;
				*) printf 'unknown\n' ;;
				esac
				return 0
			fi
		fi
	fi

	if body="$(curl -fsS --max-time 5 "$LEGACY_BUSY_URL" 2>/dev/null)"; then
		state="$(printf '%s' "$body" | python3 -c "$BUSY_PARSER" 2>/dev/null || true)"
		case "$state" in
		idle | busy\ *) printf '%s\n' "$state" ;;
		*) printf 'unknown\n' ;;
		esac
		return 0
	fi
	printf 'unknown\n'
}

# Seconds since a commit landed on main, clamped at zero. A commit timestamped
# in the future is clock skew, not evidence that main has already settled, but
# it must never block a deploy for longer than the settle window either.
target_age() {
	local target=$1 committed now
	committed="$(git log -1 --format=%ct "$target" 2>/dev/null || echo 0)"
	if ! [[ "$committed" =~ ^[0-9]+$ ]]; then
		printf '0\n'
		return 0
	fi
	now="$(date +%s)"
	if ((now > committed)); then
		printf '%s\n' "$((now - committed))"
	else
		printf '0\n'
	fi
}

main() {
	local dry_run=0 force=0 arg changes err target current target_short current_short status
	local branch upstream built settle_secs age busy state_file deployed busy_probe=1
	[[ "$BUSY_URL_EXPLICIT" -eq 1 && -z "$BUSY_URL" ]] && busy_probe=0

	for arg in "$@"; do
		case "$arg" in
		-h | --help)
			usage
			exit 0
			;;
		--dry-run) dry_run=1 ;;
		--force) force=1 ;;
		*)
			usage >&2
			exit 2
			;;
		esac
	done

	# A typo here must not silently become "deploy everything immediately" or
	# "wait thirty-five hours": refuse the run instead of guessing.
	case "$SETTLE_MINUTES" in
	'' | *[!0-9]*) die "DEPLOY_WATCH_MIN_AGE must be a whole number of minutes, got '$SETTLE_MINUTES'" ;;
	esac
	case "$MAX_DEFER_MINUTES" in
	'' | *[!0-9]*) die "DEPLOY_WATCH_MAX_DEFER must be a whole number of minutes, got '$MAX_DEFER_MINUTES'" ;;
	esac

	# One watcher at a time. The fd stays open for the whole run; the kernel
	# drops the lock if this process dies.
	exec 9>"$LOCK_FILE" || die "cannot open lock file $LOCK_FILE"
	if ! flock -n 9; then
		log "another run is in progress"
		exit 0
	fi

	cd "$ROOT" || die "cannot enter $ROOT"
	command -v git >/dev/null 2>&1 || die "git is required"
	[[ -e "$ROOT/.git" ]] || die "$ROOT is not a git checkout"
	state_file="$(git rev-parse --git-path deployed-sha)"

	changes="$(git status --porcelain --untracked-files=normal)"
	if [[ -n "$changes" ]]; then
		printf '%s\n' "$changes" >&2
		log "working tree has local changes; leaving it alone"
		exit 0
	fi

	if ! err="$(git fetch --quiet origin main 2>&1)"; then
		err="${err//$'\n'/ }"
		die "git fetch origin main failed: ${err:-unknown error}"
	fi

	target="$(git rev-parse origin/main)"
	current="$(git rev-parse HEAD)"

	# A detached rollback can return to the tracked branch before building.
	branch="$(git symbolic-ref --quiet --short HEAD || true)"
	if [[ -n "$branch" ]]; then
		upstream="$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)"
		if [[ "$upstream" != "origin/main" ]]; then
			log "checkout is on '$branch' (upstream ${upstream:-none}), not origin/main; leaving it alone"
			exit 0
		fi
		# A local commit on main leaves HEAD ahead of, or diverged from,
		# origin/main. Deploying would rebuild that same HEAD every tick, so
		# leave it for a push (or an explicit rollback) instead.
		if ! git merge-base --is-ancestor "$current" "$target"; then
			log "checkout is not behind origin/main (local commits?); leaving it alone"
			exit 0
		fi
	fi

	deployed="$(cat "$state_file" 2>/dev/null || true)"
	if [[ "$target" == "$deployed" && "$force" -eq 0 ]]; then
		log "already deployed $(git rev-parse --short "$target")"
		exit 0
	fi
	target_short="$(git rev-parse --short "$target")"

	# Let a burst of merges finish before spending a rebuild on it. The age is
	# the commit's own timestamp, so a tick that starts right after a merge sees
	# a young tip and defers; the tick after the burst builds once.
	settle_secs=$((SETTLE_MINUTES * 60))
	if ((settle_secs > 0 && force == 0)); then
		age="$(target_age "$target")"
		if ((age < settle_secs)); then
			log "origin/main $target_short moved ${age}s ago; waiting ${settle_secs}s for main to settle"
			exit 0
		fi
	fi

	if [[ "$CI_ENABLED" != "0" ]]; then
		case "$(ci_state "$target")" in
		pending)
			log "CI is still running for $target_short; retrying on a later tick"
			exit 0
			;;
		red)
			log "CI is red for $target_short; not deploying"
			exit 0
			;;
		none) warn "no CI checks reported for $target_short; deploying anyway" ;;
		green) log "CI is green for $target_short" ;;
		*) warn "CI status for $target_short is unknown; deploying anyway" ;;
		esac
	fi

	# Do not restart the stack in the middle of a song, a reply or a ringing
	# alarm. The next tick asks again; past the cap the deploy goes ahead.
	if ((force == 0 && busy_probe == 1)); then
		busy="$(busy_state)"
		if [[ "$busy" == busy\ * ]]; then
			age="$(target_age "$target")"
			if ((age < settle_secs + MAX_DEFER_MINUTES * 60)); then
				log "audio owner is busy (${busy#busy }); deferring $target_short to a later tick"
				exit 0
			fi
			warn "audio owner is still busy (${busy#busy }) after ${MAX_DEFER_MINUTES}m of deferral; deploying $target_short anyway"
		fi
	fi

	if ((dry_run == 1)); then
		log "would deploy $target_short"
		exit 0
	fi

	current_short="$(git rev-parse --short "$current")"
	log "deploying $target_short (was $current_short)"
	# Not `if ! status=$?`: the negation would report 0 and turn a failed
	# deploy into a success. Keep the branch form so the real status survives.
	if DEPLOY_EXPECTED_SHA="$target" bash "$ROOT/scripts/deploy.sh"; then
		# The ledger is written only after the approved build passes checks.
		built="$(cat "$state_file" 2>/dev/null || true)"
		if [[ "$built" != "$target" ]]; then
			die "deploy returned 0 but recorded SHA is ${built:-missing}, expected $target; refusing to report success"
		fi
		log "deployed $target_short"
	else
		status=$?
		printf 'deploy-watch: error: deploy of %s failed (exit %s); see the deploy.sh output above\n' \
			"$target_short" "$status" >&2
		exit "$status"
	fi
}

main "$@"
