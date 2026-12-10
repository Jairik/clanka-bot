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
# Backup and restore hold the same deploy flock as scripts/deploy.sh, so a
# concurrent deploy cannot restart core/assistant mid-snapshot or mid-restore.
#
# Environment:
#   COMPOSE_FILE       Compose file (default $ROOT/docker-compose.yml)
#   AGE_RECIPIENT      encryption recipient (same as --age-recipient)
#   AGE_IDENTITY_FILE  identity used to verify/restore an encrypted archive
#   BACKUP_LOCK_FILE   deploy lock path (default the checkout's deploy.lock)
#
# Restores require `core` to be stopped in the target project and no container
# anywhere on the host (even in another Compose project, read-only or not) to
# have the target volume mounted. The restore is atomic: the archive is
# extracted beside /data, existing entries are parked, the staged tree is
# swapped in, and any failure rolls the parked originals back. A successful
# restore replaces the whole volume, so stale files that are not in the archive
# are removed. A leftover /data/.clanka-prev.* from an interrupted restore
# fails the retry closed instead of being deleted, so the parked originals stay
# recoverable.
#
# Restored ownership follows the volume generation: Hermes volumes are
# 10000:10000 with /data/.env mode 0600; legacy assistant volumes use
# ASSISTANT_UID:ASSISTANT_GID (default 1000:1000) from the environment or
# $ROOT/.env, preserving /data/assistant.db mode 0600.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-$ROOT/docker-compose.yml}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

[[ -f "$SCRIPT_DIR/lib/dotenv.sh" ]] ||
	{ printf 'backup: error: missing %s\n' "$SCRIPT_DIR/lib/dotenv.sh" >&2; exit 1; }
# shellcheck source=scripts/lib/dotenv.sh
. "$SCRIPT_DIR/lib/dotenv.sh"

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
  --no-stop             do not stop/start core around the snapshot; a live
                        read-write mount of the volume still refuses
  --include-legacy      also snapshot the assistant-data, assistant-voices and
                        assistant-samples volumes read-only when they exist
  --age-recipient RCPT  encrypt with age (or set AGE_RECIPIENT)

Restore:
  --restore ARCHIVE     restore an archive instead of backing up
  --volume VOL          target volume for --restore (a Compose volume name such
                        as hermes-home, or a full Docker volume name)

  -h, --help            show this help

Restores refuse to run while core is running or while any container on the
host (including another Compose project) has the target volume mounted. The
swap is atomic: a failed restore leaves the original files in place, and a
successful restore removes files that are not in the archive. Hermes volumes
are owned by 10000:10000 with /data/.env mode 0600; legacy assistant volumes
use ASSISTANT_UID:ASSISTANT_GID (default 1000:1000) and keep /data/assistant.db
mode 0600.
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
command -v flock >/dev/null 2>&1 || die "flock is required to serialise backup and deploy"

# Hold the deploy lock for the whole run: a deploy, rollback or a second
# backup must not restart core/assistant (or restore a volume) mid-operation.
LOCK_FILE="${BACKUP_LOCK_FILE:-}"
if [[ -z "$LOCK_FILE" ]]; then
	LOCK_FILE="$(git -C "$ROOT" rev-parse --git-path deploy.lock 2>/dev/null || true)"
fi
if [[ -z "$LOCK_FILE" ]]; then
	LOCK_FILE="${TMPDIR:-/tmp}/clanka-deploy.lock"
fi
if [[ "$LOCK_FILE" != /* ]]; then
	LOCK_FILE="$ROOT/$LOCK_FILE"
fi
exec 8>"$LOCK_FILE" || die "cannot open lock file: $LOCK_FILE"
flock 8 || die "cannot lock $LOCK_FILE (another deploy or backup is running)"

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
	local cid_out img cid
	# A failed ps is a failed inspection, not "no container": fail closed so a
	# broken Docker socket never turns into a snapshot of an assumed-stopped
	# volume or a silent restart decision.
	cid_out="$(compose ps -a -q core 2>/dev/null)" ||
		die "cannot inspect the core container (is the Docker daemon running?)"
	cid="$(head -n 1 <<<"$cid_out")"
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
	local svc=$1 out
	# Fail closed: a failed `compose ps` is an error, never an empty result.
	out="$(compose ps --status running --status restarting --status paused -q "$svc" 2>/dev/null)" ||
		die "cannot inspect $svc containers (is the Docker daemon running?)"
	[[ -n "$out" ]]
}

# Every container on the host, regardless of which Compose project owns it,
# with this exact Docker volume mounted and active (running, restarting, or
# paused). Read-only mounts are included: a restore swaps files underneath the
# mount, which is unsafe even for a reader, and a paused container retains its
# mount and can resume mid-operation.
volume_mounters() {
	local volume=$1
	docker ps --filter "volume=$volume" --filter status=running --filter status=restarting --filter status=paused -q
}

# Print whether a container mounts $volume read-write, from `docker inspect`
# JSON on stdin. Exit 0 for a read-write mount, 1 for read-only, and 2 when the
# volume is not mounted or the JSON cannot be read (the caller fails closed).
mount_is_read_write() {
	local volume=$1
	python3 -I -c '
import json, sys

volume = sys.argv[1]
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(2)
containers = data if isinstance(data, list) else [data]
found = False
for container in containers:
    if not isinstance(container, dict):
        sys.exit(2)
    for mount in container.get("Mounts") or []:
        if not isinstance(mount, dict):
            continue
        if mount.get("Type") == "volume" and mount.get("Name") == volume:
            found = True
            if mount.get("RW") is True:
                sys.exit(0)
sys.exit(1 if found else 2)
' "$volume"
}

# The subset of mounted containers that can change the volume. A read-only
# mount, such as a healthy Pocket TTS reading assistant-voices:ro, cannot
# corrupt a snapshot and is not a writer. A failed inspect is a failed probe:
# an uninspectable container is never assumed safe.
volume_writers() {
	local volume=$1 ids id json state
	ids="$(volume_mounters "$volume")" || return 1
	[[ -n "$ids" ]] || return 0
	while IFS= read -r id; do
		[[ -n "$id" ]] || continue
		if ! json="$(docker inspect "$id" 2>/dev/null)"; then
			printf 'backup: error: cannot inspect container %s; refusing to assume %s has no writer\n' \
				"$id" "$volume" >&2
			return 1
		fi
		state=0
		mount_is_read_write "$volume" <<<"$json" || state=$?
		case "$state" in
		0) printf '%s\n' "$id" ;;
		1) ;;
		*)
			printf 'backup: error: container %s does not report a volume mount for %s; refusing to assume it is stopped\n' \
				"$id" "$volume" >&2
			return 1
			;;
		esac
	done <<<"$ids"
	return 0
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
	local key=$1 out=$2 volume tmp cmd writers
	volume="$(volume_name "$key")"
	docker volume inspect "$volume" >/dev/null 2>&1 || die "volume not found: $volume"
	[[ -e "$out" ]] && die "refusing to overwrite existing archive: $out"

	# A snapshot of a volume another container is writing is not a snapshot.
	# --no-stop only skips stopping core/assistant automatically; it never
	# waives this probe, so a live read-write writer is refused either way. A
	# read-only mount (a healthy tts reading assistant-voices:ro) is allowed.
	writers="$(volume_writers "$volume")" ||
		die "cannot inspect containers using $volume"
	[[ -z "$writers" ]] ||
		die "volume $volume is mounted read-write by a running container; stop it before backing up"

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

# The ownership a restore applies to a volume. Hermes volumes belong to the
# core's 10000:10000 user; the legacy assistant volumes match the Compose
# `user:` setting so assistant.db stays readable by the legacy service.
restore_owner() {
	local volume=$1 uid gid
	case "$volume" in
	hermes-home | hermes-workspace | *_hermes-home | *_hermes-workspace)
		printf '10000:10000\n'
		;;
	assistant-data | assistant-voices | assistant-samples | *_assistant-*)
		uid="${ASSISTANT_UID:-}"
		gid="${ASSISTANT_GID:-}"
		if [[ -z "$uid" ]]; then
			uid="$(dotenv_value "$ROOT/.env" ASSISTANT_UID)"
		fi
		if [[ -z "$gid" ]]; then
			gid="$(dotenv_value "$ROOT/.env" ASSISTANT_GID)"
		fi
		uid="${uid:-1000}"
		gid="${gid:-1000}"
		[[ "$uid" =~ ^[0-9]+$ ]] || die "ASSISTANT_UID must be numeric (got '$uid')"
		[[ "$gid" =~ ^[0-9]+$ ]] || die "ASSISTANT_GID must be numeric (got '$gid')"
		printf '%s:%s\n' "$uid" "$gid"
		;;
	*)
		printf '10000:10000\n'
		;;
	esac
}

# The in-container restore script. It extracts beside /data, parks every
# existing entry, swaps the staged tree in, and rolls the parked originals back
# if either phase fails. Only a fully successful swap deletes the parked tree,
# so a restore can neither lose the old files nor leave stale files behind.
#
# The container runs this under `sh`, where the shell is PID 1 and $$ is always
# 1: PID-based staging names collided between runs, and a retry after an
# interrupted restore deleted the parked originals before extracting. Staging
# names are therefore unique (mktemp) and any pre-existing .clanka-prev.* entry
# fails the restore closed before anything under /data is touched.
restore_script() {
	local owner=$1 script
	script="$(cat <<'EOSH'
set -eu
stage=""
prev=""
cleanup() {
	if [ -n "$stage" ]; then rm -rf "$stage"; fi
	# rmdir only removes an empty directory: an interrupted swap keeps the
	# parked originals (and the directory) for recovery.
	if [ -n "$prev" ]; then rmdir "$prev" 2>/dev/null || true; fi
}
trap cleanup EXIT

# A previous restore may have been interrupted after parking the original
# files in /data/.clanka-prev.<id>. Retrying would delete that parked data
# during the swap, so refuse before touching /data at all.
leftover=""
for entry in /data/.clanka-prev.*; do
	[ -e "$entry" ] || [ -L "$entry" ] || continue
	leftover="$entry"
	break
done
if [ -n "$leftover" ]; then
	printf 'restore: refusing to continue: %s holds the original files from an interrupted restore\n' "$leftover" >&2
	printf 'restore: recover it (move its entries back into /data or delete it only after recovering them), then retry\n' >&2
	exit 1
fi
command -v mktemp >/dev/null 2>&1 || {
	printf 'restore: mktemp is required to stage the restored tree safely\n' >&2
	exit 1
}

stage="$(mktemp -d /data/.clanka-restore.XXXXXX)"
tar -xzf - -C "$stage"
chown -R @OWNER@ "$stage"
if [ -f "$stage/.env" ]; then chmod 0600 "$stage/.env"; fi
if [ -f "$stage/assistant.db" ]; then chmod 0600 "$stage/assistant.db"; fi

moved=0
rollback() {
	if [ "$moved" -eq 1 ]; then
		for entry in /data/* /data/.[!.]* /data/..?*; do
			[ -e "$entry" ] || [ -L "$entry" ] || continue
			base="${entry##*/}"
			case "$base" in
			.clanka-restore.* | .clanka-prev.*) continue ;;
			esac
			rm -rf -- "$entry"
		done
	fi
	if [ -n "$prev" ]; then
		for entry in "$prev"/* "$prev"/.[!.]* "$prev"/..?*; do
			[ -e "$entry" ] || [ -L "$entry" ] || continue
			mv -- "$entry" "/data/${entry##*/}"
		done
		rmdir "$prev" 2>/dev/null || true
	fi
}

prev="$(mktemp -d /data/.clanka-prev.XXXXXX)"
swap_failed=0
for entry in /data/* /data/.[!.]* /data/..?*; do
	[ -e "$entry" ] || [ -L "$entry" ] || continue
	base="${entry##*/}"
	case "$base" in
	.clanka-restore.* | .clanka-prev.*) continue ;;
	esac
	if ! mv -- "$entry" "$prev/$base"; then
		swap_failed=1
		break
	fi
done
if [ "$swap_failed" -ne 0 ]; then
	rollback
	exit 1
fi

moved=1
swap_failed=0
for entry in "$stage"/* "$stage"/.[!.]* "$stage"/..?*; do
	[ -e "$entry" ] || [ -L "$entry" ] || continue
	if ! mv -- "$entry" "/data/${entry##*/}"; then
		swap_failed=1
		break
	fi
done
if [ "$swap_failed" -ne 0 ]; then
	rollback
	exit 1
fi

rm -rf "$prev"
rmdir "$stage"
trap - EXIT
chown @OWNER@ /data
EOSH
)"
	script="${script//@OWNER@/$owner}"
	printf '%s\n' "$script"
}

restore_main() {
	local volume image cmd owner writers encrypted=0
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

	# Refuse when ANY container on the host has the volume mounted, even a
	# read-only one from another Compose project: the swap replaces the files
	# underneath it, which corrupts a live reader as surely as a live writer.
	writers="$(volume_mounters "$volume")" ||
		die "cannot inspect containers using $volume"
	[[ -z "$writers" ]] ||
		die "volume $volume is mounted by a running container; stop it before restoring"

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

	owner="$(restore_owner "$volume")"
	cmd="$(restore_script "$owner")"
	log "restoring $RESTORE_ARCHIVE into $volume (owner $owner)"
	if [[ "$encrypted" -eq 1 ]]; then
		age --decrypt --identity "$AGE_IDENTITY_FILE" "$RESTORE_ARCHIVE" |
			docker run --rm -i --network none --user 0:0 -v "$volume:/data" --entrypoint sh "$image" -c "$cmd" ||
			die "restore failed"
	else
		docker run --rm -i --network none --user 0:0 -v "$volume:/data" --entrypoint sh "$image" -c "$cmd" \
			<"$RESTORE_ARCHIVE" || die "restore failed"
	fi
	log "restore complete; files are owned by $owner"
}

if [[ -n "$RESTORE_ARCHIVE" ]]; then
	restore_main
else
	backup_main
fi
