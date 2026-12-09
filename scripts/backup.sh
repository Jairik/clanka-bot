#!/usr/bin/env bash
# Back up and restore the Hermes core's durable named volume.
#
#   scripts/backup.sh                         # snapshot hermes-home, 0600
#   scripts/backup.sh --include-legacy        # also snapshot the legacy volumes
#   scripts/backup.sh --no-stop               # core is already stopped
#   scripts/backup.sh --age-recipient AGE1... # encrypted .tar.gz.age archive
#   scripts/backup.sh --restore FILE --volume hermes-home
#
# The archive is created by a one-shot container that mounts the named volume
# read-only, so the backup path never writes to the source. Unless --no-stop is
# passed, a running `core` service is stopped for the snapshot and started
# again afterwards (including on failure).
#
# Environment:
#   COMPOSE_FILE       Compose file (default $ROOT/docker-compose.yml)
#   AGE_RECIPIENT      encryption recipient (same as --age-recipient)
#   AGE_IDENTITY_FILE  identity used to verify/restore an encrypted archive
#
# Restores require `core` to be stopped in the target project. Extracted files
# are chowned to 10000:10000 and /data/.env is forced to mode 0600. Legacy
# volumes are never touched by a backup, and a restore only writes to the
# volume named with --volume.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-$ROOT/docker-compose.yml}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

PROJECT=""
OUT=""
NO_STOP=0
INCLUDE_LEGACY=0
AGE_RECIPIENT="${AGE_RECIPIENT:-}"
RESTORE_ARCHIVE=""
RESTORE_VOLUME=""
CONFIG_JSON=""
PROJECT_NAME=""
CORE_STOPPED=0
ASSISTANT_STOPPED=0
CURRENT_TMP=""
CREATED_ARCHIVES=()

LEGACY_VOLUMES="assistant-data assistant-voices assistant-samples"
COMPOSE_VOLUMES="hermes-home hermes-workspace assistant-data assistant-voices assistant-samples"

usage() {
	cat <<'EOF'
Usage: scripts/backup.sh [options]

Backup (default):
  --project NAME        Compose project to resolve (default: the project name
                        reported by `docker compose config`)
  --out PATH            archive path (default backups/hermes-home-<UTC>.tar.gz;
                        add .age with encryption)
  --no-stop             do not stop/start core around the snapshot
  --include-legacy      also snapshot the assistant-data, assistant-voices and
                        assistant-samples volumes read-only when they exist
  --age-recipient RCPT  encrypt with age (or set AGE_RECIPIENT)

Restore:
  --restore ARCHIVE     restore an archive instead of backing up
  --volume VOL          target volume for --restore (a Compose volume name such
                        as hermes-home, or a full Docker volume name)

  -h, --help            show this help

Restores refuse to run while core is running. The extracted tree is owned by
10000:10000 and /data/.env, when present, is mode 0600. Existing files are
overwritten by tar; use a disposable project or a stopped service.
EOF
}

die() {
	printf 'backup: error: %s\n' "$*" >&2
	exit 1
}

log() { printf 'backup: %s\n' "$*"; }

compose() {
	if [[ -n "$PROJECT" ]]; then
		docker compose -f "$COMPOSE_FILE" --project-name "$PROJECT" "$@"
	else
		docker compose -f "$COMPOSE_FILE" "$@"
	fi
}

while [[ $# -gt 0 ]]; do
	case "$1" in
	--project)
		[[ $# -ge 2 ]] || die "--project needs a value"
		PROJECT="$2"
		shift 2
		;;
	--out)
		[[ $# -ge 2 ]] || die "--out needs a value"
		OUT="$2"
		shift 2
		;;
	--no-stop)
		NO_STOP=1
		shift
		;;
	--include-legacy)
		INCLUDE_LEGACY=1
		shift
		;;
	--age-recipient)
		[[ $# -ge 2 ]] || die "--age-recipient needs a value"
		AGE_RECIPIENT="$2"
		shift 2
		;;
	--restore)
		[[ $# -ge 2 ]] || die "--restore needs an archive path"
		RESTORE_ARCHIVE="$2"
		shift 2
		;;
	--volume)
		[[ $# -ge 2 ]] || die "--volume needs a value"
		RESTORE_VOLUME="$2"
		shift 2
		;;
	-h | --help)
		usage
		exit 0
		;;
	*)
		usage >&2
		die "unknown argument: $1"
		;;
	esac
done

[[ -f "$COMPOSE_FILE" ]] || die "Compose file not found: $COMPOSE_FILE"
command -v python3 >/dev/null 2>&1 || die "python3 is required to resolve the project"
command -v tar >/dev/null 2>&1 || die "tar is required to verify archives"

resolve_project() {
	[[ -n "$PROJECT_NAME" ]] && return 0
	CONFIG_JSON="$(compose config --format json 2>/dev/null)" ||
		die "cannot resolve the Compose project (is the Docker daemon running?)"
	PROJECT_NAME="$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("name") or "")' <<<"$CONFIG_JSON")"
	PROJECT_NAME="${PROJECT_NAME:-${PROJECT:-$(basename "$ROOT")}}"
}

volume_name() {
	local key=$1
	resolve_project
	python3 -c '
import json, sys
data = json.load(sys.stdin)
volumes = data.get("volumes") or {}
entry = volumes.get(sys.argv[1]) or {}
print(entry.get("name") or (data.get("name") or sys.argv[2]) + "_" + sys.argv[1])
' "$key" "$PROJECT_NAME" <<<"$CONFIG_JSON"
}

core_image() {
	if [[ -n "${BACKUP_HELPER_IMAGE:-}" ]]; then
		printf '%s\n' "$BACKUP_HELPER_IMAGE"
		return 0
	fi
	resolve_project
	local cid img
	cid="$(compose ps -a -q core 2>/dev/null | head -n 1 || true)"
	if [[ -n "$cid" ]]; then
		img="$(docker inspect -f '{{.Image}}' "$cid" 2>/dev/null || true)"
		if [[ -n "$img" ]] && docker image inspect "$img" >/dev/null 2>&1; then
			printf '%s\n' "$img"
			return 0
		fi
	fi
	python3 -c '
import json, sys
data = json.load(sys.stdin)
image = (data.get("services") or {}).get("core", {}).get("image") or ""
print(image)
' <<<"$CONFIG_JSON"
}

service_active() {
	local svc=$1
	[[ -n "$(compose ps --status running --status restarting -q "$svc" 2>/dev/null || true)" ]]
}

core_running() {
	service_active core
}

assistant_running() {
	service_active assistant
}

restart_core() {
	if [[ "$CORE_STOPPED" -eq 1 ]]; then
		CORE_STOPPED=0
		if compose start core >/dev/null 2>&1; then
			log "started core"
		else
			printf 'backup: warning: could not restart core; run: docker compose start core\n' >&2
		fi
	fi
}

restart_assistant() {
	if [[ "$ASSISTANT_STOPPED" -eq 1 ]]; then
		ASSISTANT_STOPPED=0
		if compose start assistant >/dev/null 2>&1; then
			log "started assistant"
		else
			printf 'backup: warning: could not restart assistant; run: docker compose start assistant\n' >&2
		fi
	fi
}

cleanup_archives() {
	local file
	for file in "${CREATED_ARCHIVES[@]}"; do
		rm -f -- "$file" 2>/dev/null || true
	done
}

on_exit() {
	local status=$?
	restart_core
	restart_assistant
	[[ -n "$CURRENT_TMP" ]] && rm -f -- "$CURRENT_TMP" 2>/dev/null || true
	if ((status != 0)); then
		cleanup_archives
	fi
}
trap on_exit EXIT

verify_archive() {
	local file=$1 encrypted=${2:-0}
	[[ -s "$file" ]] || die "archive is empty: $file"
	if [[ "$encrypted" -eq 1 ]]; then
		command -v age >/dev/null 2>&1 || die "age is required to verify an encrypted archive"
		if [[ -n "${AGE_IDENTITY_FILE:-}" ]]; then
			[[ -f "$AGE_IDENTITY_FILE" ]] || die "AGE_IDENTITY_FILE not found"
			age --decrypt --identity "$AGE_IDENTITY_FILE" "$file" | tar -tzf - >/dev/null ||
				die "encrypted archive does not decrypt and list cleanly: $file"
		fi
		return 0
	fi
	tar -tzf "$file" >/dev/null || die "archive does not list cleanly: $file"
}

backup_volume() {
	local key=$1 out=$2 volume tmp cmd
	volume="$(volume_name "$key")"
	docker volume inspect "$volume" >/dev/null 2>&1 || die "volume not found: $volume"
	[[ -e "$out" ]] && die "refusing to overwrite existing archive: $out"
	mkdir -p "$(dirname "$out")"
	tmp="$(mktemp "$out.tmp.XXXXXX")"
	CURRENT_TMP="$tmp"
	chmod 600 "$tmp"

	# The source is mounted read-only. tar runs as root only so a legacy
	# volume whose files are owned by another UID stays readable; the mount
	# cannot write to the source either way.
	cmd="tar -C /data -czf - ."
	if [[ -n "$AGE_RECIPIENT" ]]; then
		command -v age >/dev/null 2>&1 || die "age is required for --age-recipient"
		docker run --rm --network none --read-only --user 0:0 \
			-v "$volume:/data:ro" --entrypoint sh "$(core_image)" -c "$cmd" |
			age --recipient "$AGE_RECIPIENT" --output "$tmp" ||
			die "snapshot failed for $volume"
	else
		docker run --rm --network none --read-only --user 0:0 \
			-v "$volume:/data:ro" --entrypoint sh "$(core_image)" -c "$cmd" >"$tmp" ||
			die "snapshot failed for $volume"
	fi
	chmod 600 "$tmp"
	if [[ -n "$AGE_RECIPIENT" ]]; then
		verify_archive "$tmp" 1
	else
		verify_archive "$tmp" 0
	fi
	mv -- "$tmp" "$out"
	CURRENT_TMP=""
	chmod 600 "$out"
	CREATED_ARCHIVES+=("$out")
	log "wrote $out ($(wc -c <"$out" | tr -d ' ') bytes, mode 600)"
}

backup_main() {
	local out dir suffix key archive
	resolve_project
	[[ -n "$(core_image)" ]] || die "the core service has no image in $COMPOSE_FILE"

	dir="$ROOT/backups"
	suffix=".tar.gz"
	[[ -n "$AGE_RECIPIENT" ]] && suffix=".tar.gz.age"
	out="${OUT:-$dir/hermes-home-${STAMP}${suffix}}"
	if [[ -n "$AGE_RECIPIENT" && "$out" != *.age ]]; then
		die "--age-recipient needs an --out ending in .tar.gz.age (got $out)"
	fi
	if [[ -z "$AGE_RECIPIENT" && "$out" == *.age ]]; then
		die "$out ends in .age but no --age-recipient/AGE_RECIPIENT is set"
	fi
	[[ -e "$out" ]] && die "refusing to overwrite existing archive: $out"

	if [[ "$NO_STOP" -ne 1 ]] && core_running; then
		log "stopping core for a consistent snapshot"
		compose stop core >/dev/null || die "could not stop core"
		CORE_STOPPED=1
	fi

	backup_volume hermes-home "$out"

	if [[ "$INCLUDE_LEGACY" -eq 1 ]]; then
		if [[ "$NO_STOP" -ne 1 ]] && assistant_running; then
			log "stopping assistant for a consistent legacy SQLite snapshot"
			compose stop assistant >/dev/null || die "could not stop assistant"
			ASSISTANT_STOPPED=1
		fi
		for key in $LEGACY_VOLUMES; do
			if ! docker volume inspect "$(volume_name "$key")" >/dev/null 2>&1; then
				log "skipping $key (volume not present)"
				continue
			fi
			archive="$(dirname "$out")/${key}-${STAMP}${suffix}"
			backup_volume "$key" "$archive"
		done
		restart_assistant
	fi

	restart_core
	log "backup complete"
}

restore_main() {
	local volume image cmd encrypted=0
	[[ -f "$RESTORE_ARCHIVE" ]] || die "archive not found: $RESTORE_ARCHIVE"
	[[ -n "$RESTORE_VOLUME" ]] || die "--restore needs --volume"
	if [[ "$RESTORE_ARCHIVE" == *.age ]]; then
		encrypted=1
		[[ -n "${AGE_IDENTITY_FILE:-}" ]] ||
			die "restoring an encrypted archive requires AGE_IDENTITY_FILE"
		[[ -f "$AGE_IDENTITY_FILE" ]] || die "AGE_IDENTITY_FILE not found"
	fi

	# Validate the archive before touching the target volume so a corrupt or
	# truncated file cannot damage existing data.
	verify_archive "$RESTORE_ARCHIVE" "$encrypted"

	resolve_project
	volume="$RESTORE_VOLUME"
	case " $COMPOSE_VOLUMES " in
	*" $RESTORE_VOLUME "*) volume="$(volume_name "$RESTORE_VOLUME")" ;;
	esac
	image="$(core_image)"
	[[ -n "$image" ]] || die "the core service has no image in $COMPOSE_FILE"

	if core_running; then
		die "core is running in project $PROJECT_NAME; stop it before restoring"
	fi

	# A wiped volume is recreated with the Compose labels so the next
	# `docker compose up` treats it as the project's own volume.
	if ! docker volume inspect "$volume" >/dev/null 2>&1; then
		local labels=()
		case " $COMPOSE_VOLUMES " in
		*" $RESTORE_VOLUME "*)
			labels=(--label "com.docker.compose.project=$PROJECT_NAME" \
				--label "com.docker.compose.volume=$RESTORE_VOLUME")
			;;
		esac
		docker volume create "${labels[@]}" "$volume" >/dev/null ||
			die "could not create volume $volume"
	fi

	# Extract into a sibling staging directory first and swap only after tar,
	# chown and mode enforcement succeed so a failed extract never overwrites
	# existing files in /data.
	cmd='set -eu
stage="/data/.clanka-restore.$$"
rm -rf "$stage"
mkdir -p "$stage"
trap "rm -rf \"$stage\"" EXIT
tar -xzf - -C "$stage"
chown -R 10000:10000 "$stage"
if [ -f "$stage/.env" ]; then chmod 0600 "$stage/.env"; fi
for entry in "$stage"/* "$stage"/.[!.]* "$stage"/..?*; do
	[ -e "$entry" ] || [ -L "$entry" ] || continue
	base="$(basename "$entry")"
	rm -rf "/data/$base"
	mv "$entry" "/data/$base"
done
rmdir "$stage"
chown 10000:10000 /data
trap - EXIT'
	log "restoring $RESTORE_ARCHIVE into $volume"
	if [[ "$encrypted" -eq 1 ]]; then
		age --decrypt --identity "$AGE_IDENTITY_FILE" "$RESTORE_ARCHIVE" |
			docker run --rm -i --network none --user 0:0 -v "$volume:/data" --entrypoint sh "$image" -c "$cmd" ||
			die "restore failed"
	else
		docker run --rm -i --network none --user 0:0 -v "$volume:/data" --entrypoint sh "$image" -c "$cmd" \
			<"$RESTORE_ARCHIVE" || die "restore failed"
	fi
	log "restore complete; files are owned by 10000:10000 and /data/.env is mode 0600"
}

if [[ -n "$RESTORE_ARCHIVE" ]]; then
	restore_main
else
	backup_main
fi
