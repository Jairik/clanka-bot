#!/usr/bin/env bash
# Black-box tests for scripts/backup.sh.
#
# Docker and age are scripted doubles on PATH; tar is real. Volumes are plain
# directories under the scenario. The docker double runs the restore script's
# own shell code against the fixture directory (with chown and mv shims), so
# the atomic swap, rollback and ownership rules are exercised for real rather
# than re-modelled by the test.
set -uo pipefail

TESTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TESTS_DIR/../.." && pwd)"
BACKUP_SRC="$REPO_ROOT/scripts/backup.sh"

TMP_BASE="${TMPDIR:-/tmp/opencode}"
mkdir -p "$TMP_BASE"
TMP="$(mktemp -d "$TMP_BASE/backup-test.XXXXXX")"
STUB_BIN="$TMP/bin"
mkdir -p "$STUB_BIN"
trap 'rm -rf "$TMP"' EXIT

# The script resolves ROOT from its own path, so run a copy rooted in a
# disposable checkout: tests can then write $ROOT/.env without touching the
# real repository.
FIXTURE_ROOT="$TMP/root"
mkdir -p "$FIXTURE_ROOT/scripts/lib"
cp "$BACKUP_SRC" "$FIXTURE_ROOT/scripts/backup.sh"
cp "$REPO_ROOT/scripts/lib/dotenv.sh" "$FIXTURE_ROOT/scripts/lib/dotenv.sh"
printf 'services: {}\n' >"$FIXTURE_ROOT/docker-compose.yml"
BACKUP_SCRIPT="$FIXTURE_ROOT/scripts/backup.sh"

PASS=0
FAIL=0
STATUS=0
OUT=""
SCENARIO=""
SECRET="backup-secret-value-0123456789"
BACKUP_ENV=()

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

assert_status() {
	local want=$1 desc=$2
	if [[ "$STATUS" == "$want" ]]; then pass; else fail "$desc: exit $STATUS, want $want"; fi
}

assert_nonzero() {
	local desc=$1
	if [[ "$STATUS" -ne 0 ]]; then pass; else fail "$desc: exit $STATUS, expected non-zero"; fi
}

assert_out_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$OUT"; then pass; else fail "$desc: output lacks '$needle'"; fi
}

assert_out_not_contains() {
	local desc=$1 needle=$2
	if ! grep -qF -- "$needle" "$OUT"; then pass; else fail "$desc: output unexpectedly contains '$needle'"; fi
}

assert_calls_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$SCENARIO/calls"; then pass; else fail "$desc: docker calls lack '$needle'"; fi
}

assert_calls_not_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$SCENARIO/calls"; then fail "$desc: docker calls unexpectedly contain '$needle'"; else pass; fi
}

assert_calls_order() {
	local desc=$1 first=$2 second=$3 first_line second_line
	first_line="$(grep -nF -- "$first" "$SCENARIO/calls" | head -n 1 | cut -d: -f1)"
	second_line="$(grep -nF -- "$second" "$SCENARIO/calls" | head -n 1 | cut -d: -f1)"
	if [[ -n "$first_line" && -n "$second_line" && "$first_line" -lt "$second_line" ]]; then
		pass
	else
		fail "$desc: expected '$first' before '$second'"
	fi
}

assert_file_mode() {
	local desc=$1 path=$2 want=$3 got
	got="$(stat -c '%a' "$path" 2>/dev/null || true)"
	if [[ "$got" == "$want" ]]; then pass; else fail "$desc: mode $got, want $want"; fi
}

assert_chown_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$SCENARIO/chown-calls" 2>/dev/null; then pass; else fail "$desc: chown calls lack '$needle'"; fi
}

assert_chown_not_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$SCENARIO/chown-calls" 2>/dev/null; then fail "$desc: chown calls unexpectedly contain '$needle'"; else pass; fi
}

assert_no_restore_leftovers() {
	local desc=$1 dir=$2
	if grep -q . < <(find "$dir" -maxdepth 1 \( -name '.clanka-restore.*' -o -name '.clanka-prev.*' \) -print -quit 2>/dev/null); then
		fail "$desc: staging or previous directory was left behind"
	else
		pass
	fi
}

assert_restore_cmd_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$SCENARIO/restore-cmd" 2>/dev/null; then pass; else fail "$desc: restore script lacks '$needle'"; fi
}

assert_restore_cmd_not_contains() {
	local desc=$1 needle=$2
	if grep -qF -- "$needle" "$SCENARIO/restore-cmd" 2>/dev/null; then fail "$desc: restore script unexpectedly contains '$needle'"; else pass; fi
}

tree_state() {
	local dir=$1
	find "$dir" -type f -exec sha256sum {} + 2>/dev/null | sort
}

assert_archive_contains() {
	local desc=$1 path=$2 needle=$3
	if grep -qF -- "$needle" < <(tar -tzf "$path" 2>/dev/null); then pass; else fail "$desc: archive lacks '$needle'"; fi
}

write_stubs() {
	cat >"$STUB_BIN/docker" <<'STUB'
#!/usr/bin/env bash
set -uo pipefail
dir="${STUB_DIR:?STUB_DIR is required}"
printf 'docker %s\n' "$*" >>"$dir/calls"

cmd="${1:-}"
shift || true
case "$cmd" in
compose)
	while [[ $# -gt 0 ]]; do
		case "$1" in
		-f | --file | --project-name | --project-directory | --env-file) shift 2 ;;
		*) break ;;
		esac
	done
	sub="${1:-}"
	shift || true
	printf 'compose %s %s\n' "$sub" "$*" >>"$dir/calls"
	case "$sub" in
	config) cat "$dir/config.json" ;;
	ps)
		if [[ -f "$dir/compose-ps-fails" ]]; then
			echo "Cannot connect to the Docker daemon" >&2
			exit 1
		fi
		svc="${*: -1}"
		case "$svc" in
		assistant)
			if [[ -f "$dir/assistant-running" ]]; then echo "cid-assistant"; fi
			;;
		core)
			if [[ -f "$dir/core-running" || -f "$dir/core-restarting" ]]; then echo "cid-core"; fi
			;;
		esac
		;;
	stop)
		svc="${1:-core}"
		rm -f "$dir/${svc}-running" "$dir/${svc}-restarting"
		echo "stopped $svc" >>"$dir/lifecycle"
		;;
	start)
		svc="${1:-core}"
		: >"$dir/${svc}-running"
		echo "started $svc" >>"$dir/lifecycle"
		;;
	*) echo "stub compose $sub" ;;
	esac
	;;
volume)
	sub="${1:-}"
	shift || true
	case "$sub" in
	inspect)
		[[ -d "$dir/volumes/${1:-}" ]]
		;;
	create)
		for last; do :; done
		mkdir -p "$dir/volumes/$last"
		;;
	*) echo "stub docker volume $sub" ;;
	esac
	;;
ps)
	# Host-wide writer probe: `docker ps --filter volume=NAME ... -q`.
	if [[ -f "$dir/docker-ps-fails" ]]; then
		echo "Cannot connect to the Docker daemon" >&2
		exit 1
	fi
	vol=""
	want_paused=0
	for arg in "$@"; do
		case "$arg" in
		volume=*) vol="${arg#volume=}" ;;
		status=paused) want_paused=1 ;;
		esac
	done
	if [[ -n "$vol" && -f "$dir/mounts/$vol" ]]; then
		cat "$dir/mounts/$vol"
	fi
	if [[ "$want_paused" -eq 1 && -n "$vol" && -f "$dir/paused-mounts/$vol" ]]; then
		cat "$dir/paused-mounts/$vol"
	fi
	if [[ -n "$vol" && -f "$dir/foreign-writer-$vol" ]]; then
		echo "foreign-container-$vol"
	fi
	;;
inspect)
	# Container mounts for the writer probe come from mount-json/<cid>.
	# Everything else (core_image's -f '{{.Image}}' probe) keeps the generic
	# passthrough this stub has always had.
	target=""
	for last; do :; done
	target="${last:-}"
	if [[ -f "$dir/mount-json/$target" ]]; then
		if [[ -f "$dir/inspect-fails" ]]; then
			echo "Error response from daemon: no such container" >&2
			exit 1
		fi
		cat "$dir/mount-json/$target"
		exit 0
	fi
	echo "stub docker inspect $*"
	;;
run)
	vol=""
	cmdstr=""
	args=("$@")
	for ((i = 0; i < ${#args[@]}; i++)); do
		case "${args[i]}" in
		-v | --volume)
			mount="${args[i + 1]}"
			vol="${mount%%:*}"
			i=$((i + 1))
			;;
		-c)
			cmdstr="${args[i + 1]}"
			i=$((i + 1))
			;;
		esac
	done
	printf 'run vol=%s cmd=%s\n' "$vol" "$cmdstr" >>"$dir/calls"
	[[ -n "$vol" && -n "$cmdstr" ]] || {
		echo "stub docker run: missing mount or command" >&2
		exit 2
	}
	vdir="$dir/volumes/$vol"
	if [[ "$cmdstr" == *".clanka-restore."* && "$cmdstr" == *"tar -xzf -"* ]]; then
		mkdir -p "$vdir"
		stdin_file="$(mktemp "$dir/stdin.XXXXXX")"
		cat >"$stdin_file"
		printf '%s\n' "$cmdstr" >"$dir/restore-cmd"
		# Run the real in-container script against the fixture directory:
		# /data is its only absolute path, and chown/mv are shims on PATH.
		real_cmd="${cmdstr//\/data/$vdir}"
		if ! STUB_DIR="$dir" sh -c "$real_cmd" <"$stdin_file"; then
			rm -f "$stdin_file"
			echo "restore script failed" >&2
			exit 2
		fi
		rm -f "$stdin_file"
		touch "$dir/restored"
		exit 0
	fi
	if [[ -f "$dir/broken-tar" ]]; then
		echo "tar: unexpected EOF" >&2
		exit 2
	fi
	if [[ "$cmdstr" == *"tar -C /data -czf - ."* ]]; then
		tar -czf - -C "$vdir" .
	elif [[ "$cmdstr" == *"tar -C /data -cf - ."* ]]; then
		tar -cf - -C "$vdir" .
	else
		echo "stub docker run: unknown command $cmdstr" >&2
		exit 2
	fi
	;;
*) echo "stub docker $cmd $*" ;;
esac
STUB
	chmod +x "$STUB_BIN/docker"

	cat >"$STUB_BIN/age" <<'STUB'
#!/usr/bin/env bash
set -uo pipefail
#{STUB_DIR is required}
out=""
decrypt=0
last=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
	case "${args[i]}" in
	--output | -o)
		out="${args[i + 1]}"
		i=$((i + 1))
		;;
	-d | --decrypt) decrypt=1 ;;
	-i | --identity)
		i=$((i + 1))
		;;
	esac
	last="${args[i]}"
done
if [[ "$decrypt" -eq 1 ]]; then
	cat "$last"
else
	[[ -n "$out" ]] || exit 2
	cat >"$out"
fi
STUB
	chmod +x "$STUB_BIN/age"

	# Ownership is recorded, not applied: the tests run as a normal user while
	# the container would run as root.
	cat >"$STUB_BIN/chown" <<'STUB'
#!/usr/bin/env bash
set -uo pipefail
dir="${STUB_DIR:?STUB_DIR is required}"
printf 'chown %s\n' "$*" >>"$dir/chown-calls"
exit 0
STUB
	chmod +x "$STUB_BIN/chown"

	# Fail the Nth staged -> /data move when a scenario arms fail-swap, so the
	# real rollback path runs after a partially applied new tree.
	cat >"$STUB_BIN/mv" <<'STUB'
#!/usr/bin/env bash
set -uo pipefail
dir="${STUB_DIR:?STUB_DIR is required}"
src=""
dst=""
for arg in "$@"; do
	[[ "$arg" == "--" ]] && continue
	if [[ -z "$src" ]]; then src="$arg"; else dst="$arg"; fi
done
if [[ -f "$dir/fail-swap" && "$src" == */.clanka-restore.* && "$dst" == "$dir/volumes/"* ]]; then
	count="$(cat "$dir/stage-moves" 2>/dev/null || echo 0)"
	count=$((count + 1))
	echo "$count" >"$dir/stage-moves"
	if ((count >= $(cat "$dir/fail-swap"))); then
		rm -f "$dir/fail-swap"
		exit 1
	fi
fi
real="/usr/bin/mv"
[[ -x "$real" ]] || real="/bin/mv"
exec "$real" "$@"
STUB
	chmod +x "$STUB_BIN/mv"
}

write_stubs

new_scenario() {
	SCENARIO="$(mktemp -d "$TMP/scenario.XXXXXX")"
	mkdir -p "$SCENARIO/volumes"
	: >"$SCENARIO/calls"
	: >"$SCENARIO/lifecycle"
	: >"$SCENARIO/core-running"
	rm -f "$FIXTURE_ROOT/.env"
	cat >"$SCENARIO/config.json" <<'JSON'
{
  "name": "testproj",
  "services": {"core": {"image": "clanka/core:test"}},
  "volumes": {
    "hermes-home": {"name": "testproj_hermes-home"},
    "hermes-workspace": {"name": "testproj_hermes-workspace"},
    "assistant-data": {"name": "testproj_assistant-data"},
    "assistant-voices": {"name": "testproj_assistant-voices"},
    "assistant-samples": {"name": "testproj_assistant-samples"}
  }
}
JSON
	unset AGE_RECIPIENT AGE_IDENTITY_FILE 2>/dev/null || true
	BACKUP_ENV=()
}

make_volume() {
	local name=$1
	mkdir -p "$SCENARIO/volumes/testproj_$name"
	printf 'marker for %s\n' "$name" >"$SCENARIO/volumes/testproj_$name/marker.txt"
}

# Register a running container that mounts the volume. rw is true or false,
# so the tests can tell a real writer from a healthy read-only reader (the
# Pocket TTS case on assistant-voices:ro).
add_mount() {
	local volume=$1 cid=$2 rw=$3
	mkdir -p "$SCENARIO/mounts" "$SCENARIO/mount-json"
	printf '%s\n' "$cid" >>"$SCENARIO/mounts/$volume"
	cat >"$SCENARIO/mount-json/$cid" <<JSON
[{"Mounts":[{"Type":"volume","Name":"$volume","RW":$rw}]}]
JSON
}

run_backup() {
	OUT="$(mktemp "$TMP/output.XXXXXX")"
	STATUS=0
	(
		export PATH="$STUB_BIN:$PATH"
		export STUB_DIR="$SCENARIO"
		export BACKUP_LOCK_FILE="$SCENARIO/deploy.lock"
		env -u ASSISTANT_UID -u ASSISTANT_GID "${BACKUP_ENV[@]}" \
			bash "$BACKUP_SCRIPT" "$@"
	) >"$OUT" 2>&1 || STATUS=$?
	BACKUP_ENV=()
}

test_help() {
	new_scenario
	run_backup --help
	assert_status 0 "help exits zero"
	assert_out_contains "help prints the modes" "--restore ARCHIVE"
	if [[ -s "$SCENARIO/calls" ]]; then fail "help must not call docker"; else pass; fi
}

test_backup_stops_and_restarts_core() {
	local out
	new_scenario
	make_volume hermes-home
	printf 'SECRET=%s\n' "$SECRET" >"$SCENARIO/volumes/testproj_hermes-home/.env"
	out="$TMP/hermes-home.tar.gz"
	run_backup --project testproj --out "$out"
	assert_status 0 "backup succeeds"
	assert_calls_contains "core is stopped" "compose stop core"
	assert_calls_contains "core is restarted" "compose start core"
	assert_calls_order "the snapshot runs while core is stopped" "compose stop core" "run vol=testproj_hermes-home"
	assert_calls_order "core restarts after the snapshot" "run vol=testproj_hermes-home" "compose start core"
	assert_calls_contains "the source is mounted read-only" "testproj_hermes-home:/data:ro"
	assert_file_mode "the archive is 0600" "$out" 600
	assert_archive_contains "the archive lists the volume content" "$out" "./marker.txt"
	assert_out_contains "the archive path is reported" "$out"
	assert_out_not_contains "the secret is not printed" "$SECRET"
	[[ -f "$SCENARIO/deploy.lock" ]] && pass || fail "the shared deploy lock file was not used"
}

test_no_stop_leaves_core_running() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/no-stop.tar.gz"
	run_backup --project testproj --out "$out" --no-stop
	assert_status 0 "no-stop backup succeeds"
	assert_calls_not_contains "core is not stopped" "compose stop core"
	assert_calls_not_contains "core is not started" "compose start core"
	[[ -f "$SCENARIO/core-running" ]] && pass || fail "no-stop leaves core running"
}

test_stopped_core_is_not_started() {
	local out
	new_scenario
	make_volume hermes-home
	rm -f "$SCENARIO/core-running"
	out="$TMP/stopped.tar.gz"
	run_backup --project testproj --out "$out"
	assert_status 0 "backup of a stopped project succeeds"
	assert_calls_not_contains "core is not stopped" "compose stop core"
	assert_calls_not_contains "core is not started" "compose start core"
	[[ -f "$out" ]] && pass || fail "archive was not created"
}

test_existing_archive_is_refused_before_stopping_core() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/existing.tar.gz"
	echo "occupied" >"$out"
	run_backup --project testproj --out "$out"
	assert_nonzero "an existing archive fails"
	assert_out_contains "the refusal explains itself" "refusing to overwrite"
	assert_calls_not_contains "core was not stopped for a refused backup" "compose stop core"
}

test_missing_volume_fails_and_restarts_core() {
	local out
	new_scenario
	out="$TMP/missing.tar.gz"
	run_backup --project testproj --out "$out"
	assert_nonzero "a missing hermes-home volume fails"
	assert_out_contains "the missing volume is named" "volume not found"
	assert_calls_contains "core was restarted after the failure" "compose start core"
	[[ ! -e "$out" ]] && pass || fail "a failed backup must not leave an archive"
}

test_include_legacy_is_read_only_and_complete() {
	local out before after
	new_scenario
	make_volume hermes-home
	make_volume assistant-data
	make_volume assistant-voices
	make_volume assistant-samples
	printf 'voice-state\n' >"$SCENARIO/volumes/testproj_assistant-voices/voice.safetensors"
	before="$(find "$SCENARIO/volumes/testproj_assistant-voices" -type f -exec sha256sum {} + | sort)"
	out="$TMP/with-legacy.tar.gz"
	run_backup --project testproj --out "$out" --include-legacy
	after="$(find "$SCENARIO/volumes/testproj_assistant-voices" -type f -exec sha256sum {} + | sort)"
	assert_status 0 "legacy backup succeeds"
	assert_out_contains "the legacy archive is reported" "assistant-data-"
	assert_calls_contains "assistant-data is read-only" "testproj_assistant-data:/data:ro"
	assert_calls_contains "assistant-voices is read-only" "testproj_assistant-voices:/data:ro"
	assert_calls_contains "assistant-samples is read-only" "testproj_assistant-samples:/data:ro"
	[[ "$before" == "$after" ]] && pass || fail "the legacy voice volume changed during backup"
	local archive
	for archive in "$TMP"/assistant-data-*.tar.gz; do
		[[ -f "$archive" ]] || fail "assistant-data archive was not created"
	done
	for archive in "$TMP"/assistant-voices-*.tar.gz; do
		[[ -f "$archive" ]] || fail "assistant-voices archive was not created"
		assert_archive_contains "the voice state is in its archive" "$archive" "./voice.safetensors"
	done
}

test_include_legacy_skips_missing_volumes() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/partial-legacy.tar.gz"
	run_backup --project testproj --out "$out" --include-legacy
	assert_status 0 "a missing legacy volume is not fatal"
	assert_out_contains "the skip is explicit" "skipping assistant-data (volume not present)"
	assert_calls_not_contains "a missing legacy volume is never mounted" "testproj_assistant-data:/data"
}

test_age_archive() {
	local out
	new_scenario
	make_volume hermes-home
	printf 'SECRET=%s\n' "$SECRET" >"$SCENARIO/volumes/testproj_hermes-home/.env"
	out="$TMP/hermes-home.tar.gz.age"
	run_backup --project testproj --out "$out" --age-recipient age1synthetic
	assert_status 0 "age backup succeeds"
	assert_file_mode "the encrypted archive is 0600" "$out" 600
	assert_out_contains "the encrypted archive is reported" "$out"
	assert_calls_contains "the gzipped stream is encrypted by age" "tar -C /data -czf - ."
	assert_out_not_contains "the secret is not printed" "$SECRET"
}

test_age_suffix_is_required() {
	new_scenario
	make_volume hermes-home
	run_backup --project testproj --out "$TMP/plain-name.tar.gz" --age-recipient age1synthetic
	assert_nonzero "an age recipient with a plain name fails"
	assert_out_contains "the suffix requirement is named" "ending in .tar.gz.age"
}

test_age_without_recipient_is_refused() {
	new_scenario
	make_volume hermes-home
	run_backup --project testproj --out "$TMP/wrong.tar.gz.age"
	assert_nonzero "a .age name without a recipient fails"
	assert_out_contains "the missing recipient is named" "no --age-recipient"
}

test_restore_refuses_a_running_core() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/restore-running.tar.gz"
	run_backup --project testproj --out "$out"
	STATUS=0
	run_backup --project testproj --restore "$out" --volume hermes-home
	assert_nonzero "restore refuses while core runs"
	assert_out_contains "the running refusal is explained" "core is running"
	assert_calls_not_contains "no restore container is started" "tar -xzf -"
}

test_restore_writes_the_volume_and_permissions() {
	local out envfile
	new_scenario
	make_volume hermes-home
	envfile="$SCENARIO/volumes/testproj_hermes-home/.env"
	printf 'SECRET=%s\n' "$SECRET" >"$envfile"
	out="$TMP/restore.tar.gz"
	run_backup --project testproj --out "$out"
	assert_status 0 "source backup succeeds"
	rm -f "$SCENARIO/core-running"
	rm -rf "$SCENARIO/volumes/testproj_hermes-home"
	: >"$SCENARIO/calls"
	run_backup --project testproj --restore "$out" --volume hermes-home
	assert_status 0 "restore succeeds"
	[[ -f "$SCENARIO/volumes/testproj_hermes-home/marker.txt" ]] && pass || fail "the marker was not restored"
	[[ -f "$SCENARIO/restored" ]] && pass || fail "the restore container did not run"
	assert_file_mode "/data/.env was not mode 0600" "$SCENARIO/volumes/testproj_hermes-home/.env" 600
	assert_calls_contains "restore extracts into the target volume" "testproj_hermes-home:/data"
	assert_calls_contains "restore forces the durable env mode" "chmod 0600"
	assert_chown_contains "restore chowns to the hermes user" "chown -R 10000:10000"
	assert_chown_not_contains "a hermes restore does not use the legacy owner" "1000:1000"
	assert_restore_cmd_contains "restore stages through a unique mktemp directory" "mktemp -d /data/.clanka-restore.XXXXXX"
	assert_restore_cmd_contains "restore parks through a unique mktemp directory" "mktemp -d /data/.clanka-prev.XXXXXX"
	assert_restore_cmd_not_contains "restore never names staging by PID" ".clanka-restore.\$\$"
	assert_no_restore_leftovers "a successful restore cleans its staging directories" "$SCENARIO/volumes/testproj_hermes-home"
	assert_out_not_contains "restore does not print the secret" "$SECRET"
}

test_restore_removes_stale_files() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/stale.tar.gz"
	run_backup --project testproj --out "$out"
	assert_status 0 "source backup succeeds"
	printf 'stale-state\n' >"$SCENARIO/volumes/testproj_hermes-home/stale.txt"
	rm -f "$SCENARIO/core-running"
	run_backup --project testproj --restore "$out" --volume hermes-home
	assert_status 0 "restore succeeds"
	[[ ! -e "$SCENARIO/volumes/testproj_hermes-home/stale.txt" ]] &&
		pass || fail "a successful restore must remove files that are not in the archive"
	[[ -f "$SCENARIO/volumes/testproj_hermes-home/marker.txt" ]] &&
		pass || fail "the archive content was not restored"
	assert_no_restore_leftovers "the stale-file restore cleans its staging directories" "$SCENARIO/volumes/testproj_hermes-home"
}

test_restore_rolls_back_a_mid_swap_failure() {
	local out volume_dir
	new_scenario
	make_volume hermes-home
	volume_dir="$SCENARIO/volumes/testproj_hermes-home"
	printf 'SECRET=%s\n' "$SECRET" >"$volume_dir/.env"
	out="$TMP/atomic.tar.gz"
	run_backup --project testproj --out "$out"
	assert_status 0 "source backup succeeds"
	# The live tree now differs from the archive: the restore must put these
	# originals back when the swap fails partway.
	printf 'ORIGINAL=%s\n' "$SECRET" >"$volume_dir/.env"
	printf 'original-data\n' >"$volume_dir/keep.txt"
	rm -f "$SCENARIO/core-running"
	printf '2\n' >"$SCENARIO/fail-swap"
	run_backup --project testproj --restore "$out" --volume hermes-home
	assert_nonzero "a failed swap fails the restore"
	assert_out_contains "the failed swap is reported" "restore failed"
	if [[ "$(cat "$volume_dir/.env")" == "ORIGINAL=$SECRET" ]]; then pass; else fail "the original .env was not rolled back"; fi
	[[ "$(cat "$volume_dir/keep.txt" 2>/dev/null)" == "original-data" ]] &&
		pass || fail "the original file was not rolled back"
	[[ -f "$volume_dir/marker.txt" ]] && pass || fail "the pre-existing marker was not rolled back"
	[[ ! -e "$SCENARIO/restored" ]] && pass || fail "a failed swap must not report success"
	assert_no_restore_leftovers "the failed swap cleans its staging directories" "$volume_dir"
	assert_out_not_contains "the failed restore does not print the secret" "$SECRET"
}

test_restore_refuses_a_foreign_volume_writer() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/foreign.tar.gz"
	run_backup --project testproj --out "$out"
	assert_status 0 "source backup succeeds"
	rm -f "$SCENARIO/core-running"
	: >"$SCENARIO/foreign-writer-testproj_hermes-home"
	run_backup --project testproj --restore "$out" --volume hermes-home
	assert_nonzero "a container from another project writing the volume refuses the restore"
	assert_out_contains "the foreign writer is explained" "is mounted by a running container"
	assert_calls_not_contains "a foreign writer prevents the restore container" "tar -xzf - -C"
}

test_backup_fails_closed_when_compose_ps_fails() {
	local out
	new_scenario
	make_volume hermes-home
	: >"$SCENARIO/compose-ps-fails"
	out="$TMP/ps-fails.tar.gz"
	run_backup --project testproj --out "$out"
	assert_nonzero "a failed compose ps fails the backup"
	assert_out_contains "the ps failure is not treated as empty" "cannot inspect"
	assert_calls_not_contains "a failed ps never snapshots the volume" "run vol=testproj_hermes-home"
	[[ ! -e "$out" ]] && pass || fail "a failed ps must not leave an archive"
}

test_backup_fails_closed_when_docker_ps_fails() {
	local out
	new_scenario
	make_volume hermes-home
	: >"$SCENARIO/docker-ps-fails"
	out="$TMP/writer-ps-fails.tar.gz"
	run_backup --project testproj --out "$out"
	assert_nonzero "a failed writer probe fails the backup"
	assert_out_contains "the writer probe failure is explained" "cannot inspect containers using"
	assert_calls_not_contains "a failed writer probe never snapshots the volume" "run vol=testproj_hermes-home"
	assert_calls_contains "core is restarted after the failure" "compose start core"
	[[ ! -e "$out" ]] && pass || fail "a failed writer probe must not leave an archive"
}

test_restore_legacy_volume_uses_assistant_owner_from_env_file() {
	local out
	new_scenario
	make_volume hermes-home
	printf 'SECRET=%s\n' "$SECRET" >"$SCENARIO/volumes/testproj_hermes-home/.env"
	printf 'legacy database\n' >"$SCENARIO/volumes/testproj_hermes-home/assistant.db"
	chmod 0644 "$SCENARIO/volumes/testproj_hermes-home/assistant.db"
	out="$TMP/legacy-owner.tar.gz"
	run_backup --project testproj --out "$out"
	assert_status 0 "source backup succeeds"
	cat >"$FIXTURE_ROOT/.env" <<'EOF'
ASSISTANT_UID=1001
ASSISTANT_GID=1002
EOF
	make_volume assistant-data
	rm -f "$SCENARIO/core-running"
	run_backup --project testproj --restore "$out" --volume assistant-data
	assert_status 0 "a legacy volume restore succeeds"
	assert_chown_contains "the legacy volume uses ASSISTANT_UID:GID from .env" "chown -R 1001:1002"
	assert_chown_not_contains "the legacy volume is not chowned to the core user" "10000:10000"
	assert_file_mode "assistant.db keeps mode 0600" "$SCENARIO/volumes/testproj_assistant-data/assistant.db" 600
}

test_restore_legacy_volume_uses_process_env_owner() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/legacy-env-owner.tar.gz"
	run_backup --project testproj --out "$out"
	assert_status 0 "source backup succeeds"
	make_volume assistant-samples
	rm -f "$SCENARIO/core-running"
	BACKUP_ENV=(ASSISTANT_UID=2001 ASSISTANT_GID=2002)
	run_backup --project testproj --restore "$out" --volume assistant-samples
	assert_status 0 "an env-owned legacy restore succeeds"
	assert_chown_contains "the process environment wins over the default" "chown -R 2001:2002"
}

test_restore_accepts_a_full_docker_volume_name() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/full-name.tar.gz"
	run_backup --project testproj --out "$out"
	rm -f "$SCENARIO/core-running"
	mkdir -p "$SCENARIO/volumes/custom_volume"
	run_backup --project testproj --restore "$out" --volume custom_volume
	assert_status 0 "restore to an explicit Docker volume succeeds"
	assert_calls_contains "the full name is used verbatim" "custom_volume:/data"
}

test_corrupt_snapshot_fails_without_an_archive() {
	local out
	new_scenario
	make_volume hermes-home
	: >"$SCENARIO/broken-tar"
	out="$TMP/corrupt.tar.gz"
	run_backup --project testproj --out "$out"
	assert_nonzero "a corrupt snapshot fails"
	[[ ! -e "$out" ]] && pass || fail "a corrupt snapshot must not publish an archive"
	assert_calls_contains "core is restarted after the corrupt snapshot" "compose start core"
}

test_age_restore_requires_an_identity() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/restore.tar.gz.age"
	run_backup --project testproj --out "$out" --age-recipient age1synthetic
	rm -f "$SCENARIO/core-running"
	run_backup --project testproj --restore "$out" --volume hermes-home
	assert_nonzero "an age restore without an identity fails"
	assert_out_contains "the identity requirement is named" "AGE_IDENTITY_FILE"

	out="$TMP/restore-with-id.tar.gz.age"
	run_backup --project testproj --out "$out" --age-recipient age1synthetic
	printf 'synthetic-age-identity\n' >"$TMP/age-identity"
	AGE_IDENTITY_FILE="$TMP/age-identity"
	export AGE_IDENTITY_FILE
	rm -f "$SCENARIO/core-running"
	rm -rf "$SCENARIO/volumes/testproj_hermes-home"
	run_backup --project testproj --restore "$out" --volume hermes-home
	unset AGE_IDENTITY_FILE
	assert_status 0 "an age restore with an identity succeeds"
	[[ -f "$SCENARIO/volumes/testproj_hermes-home/marker.txt" ]] && pass || fail "the age restore did not extract"
}

test_corrupt_restore_leaves_existing_files_untouched() {
	local bad="$TMP/truncated.tar.gz"
	new_scenario
	make_volume hermes-home
	printf 'original-data\n' >"$SCENARIO/volumes/testproj_hermes-home/keep.txt"
	rm -f "$SCENARIO/core-running"
	printf 'not-a-valid-gzip-archive' >"$bad"
	run_backup --project testproj --restore "$bad" --volume hermes-home
	assert_nonzero "restoring a corrupt archive fails"
	[[ "$(cat "$SCENARIO/volumes/testproj_hermes-home/keep.txt")" == "original-data" ]] && pass ||
		fail "corrupt restore must leave existing volume files untouched"
	assert_calls_not_contains "corrupt archive fails before launching restore container" "tar -xzf - -C"
}

test_include_legacy_stops_and_restarts_running_assistant() {
	local out
	new_scenario
	make_volume hermes-home
	make_volume assistant-data
	: >"$SCENARIO/assistant-running"
	out="$TMP/legacy-stop.tar.gz"
	run_backup --project testproj --out "$out" --include-legacy
	assert_status 0 "legacy backup with running assistant succeeds"
	assert_calls_order "assistant stops before assistant-data snapshot" "compose stop assistant" "run vol=testproj_assistant-data"
	assert_calls_order "assistant restarts after assistant-data snapshot" "run vol=testproj_assistant-data" "compose start assistant"
}

test_read_only_mount_does_not_block_legacy_backup() {
	local out
	new_scenario
	make_volume hermes-home
	make_volume assistant-voices
	# Healthy Pocket TTS mounts assistant-voices read-only; that reader must
	# not abort the documented --include-legacy backup.
	add_mount testproj_assistant-voices cid-tts false
	out="$TMP/ro-legacy.tar.gz"
	run_backup --project testproj --out "$out" --include-legacy
	assert_status 0 "a read-only volume reader does not block the backup"
	assert_calls_contains "assistant-voices is still snapshotted" "run vol=testproj_assistant-voices"
	assert_out_not_contains "the read-only mount is not reported as a writer" "mounted read-write"
}

test_read_write_mount_blocks_backup_even_with_no_stop() {
	local out
	new_scenario
	make_volume hermes-home
	add_mount testproj_hermes-home cid-writer true
	out="$TMP/rw-no-stop.tar.gz"
	run_backup --project testproj --out "$out" --no-stop
	assert_nonzero "a live read-write writer fails the backup with --no-stop"
	assert_out_contains "the refusal names the read-write mount" "mounted read-write"
	assert_calls_not_contains "no snapshot runs while a writer holds the volume" "run vol=testproj_hermes-home"
	[[ ! -e "$out" ]] && pass || fail "a refused backup must not leave an archive"
}

test_uninspectable_writer_fails_closed() {
	local out
	new_scenario
	make_volume hermes-home
	add_mount testproj_hermes-home cid-mystery true
	: >"$SCENARIO/inspect-fails"
	out="$TMP/uninspectable.tar.gz"
	run_backup --project testproj --out "$out" --no-stop
	assert_nonzero "a failed docker inspect fails the backup"
	assert_out_contains "the inspect failure is explained" "cannot inspect container"
	assert_calls_not_contains "an uninspectable container never yields a snapshot" "run vol=testproj_hermes-home"
}

test_read_only_mount_blocks_restore() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/ro-restore.tar.gz"
	run_backup --project testproj --out "$out"
	assert_status 0 "source backup succeeds"
	rm -f "$SCENARIO/core-running"
	# A restore swaps files underneath the mount, so even a read-only reader
	# must be stopped first.
	add_mount testproj_hermes-home cid-reader false
	run_backup --project testproj --restore "$out" --volume hermes-home
	assert_nonzero "a read-only mount still refuses the restore"
	assert_out_contains "the mounted reader is explained" "is mounted by a running container"
	assert_calls_not_contains "no restore container runs beside the reader" "tar -xzf - -C"
}

test_restore_refuses_a_parked_previous_tree() {
	local out volume_dir before after
	new_scenario
	make_volume hermes-home
	volume_dir="$SCENARIO/volumes/testproj_hermes-home"
	printf 'ORIGINAL=%s\n' "$SECRET" >"$volume_dir/.env"
	out="$TMP/interrupted.tar.gz"
	run_backup --project testproj --out "$out"
	assert_status 0 "source backup succeeds"
	rm -f "$SCENARIO/core-running"
	# An interrupted restore parked the original entries here. A retry must
	# refuse instead of deleting them while it swaps in the archive.
	mkdir -p "$volume_dir/.clanka-prev.abc123"
	printf 'ORIGINAL=%s\n' "$SECRET" >"$volume_dir/.clanka-prev.abc123/.env"
	printf 'parked original\n' >"$volume_dir/.clanka-prev.abc123/keep.txt"
	printf 'live state\n' >"$volume_dir/live.txt"
	before="$(tree_state "$volume_dir")"
	run_backup --project testproj --restore "$out" --volume hermes-home
	after="$(tree_state "$volume_dir")"
	assert_nonzero "a retry over a parked previous tree fails closed"
	assert_out_contains "the refusal names the leftover" ".clanka-prev.abc123"
	assert_out_contains "the refusal explains the interrupted restore" "interrupted restore"
	[[ "$before" == "$after" ]] && pass || fail "the retry changed the volume despite the parked originals"
	[[ -f "$volume_dir/.clanka-prev.abc123/keep.txt" ]] && pass || fail "the parked original file was deleted"
	[[ "$(cat "$volume_dir/.clanka-prev.abc123/.env")" == "ORIGINAL=$SECRET" ]] && pass || fail "the parked .env was changed"
	[[ "$(cat "$volume_dir/live.txt")" == "live state" ]] && pass || fail "the live tree was overwritten"
	[[ ! -e "$SCENARIO/restored" ]] && pass || fail "a refused restore must not report success"
	if grep -q . < <(find "$volume_dir" -maxdepth 1 -name '.clanka-restore.*' -print -quit); then
		fail "a refused restore left a staging directory behind"
	else
		pass
	fi
}

test_restore_refuses_restarting_core() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/restarting.tar.gz"
	run_backup --project testproj --out "$out"
	rm -f "$SCENARIO/core-running"
	: >"$SCENARIO/core-restarting"
	run_backup --project testproj --restore "$out" --volume hermes-home
	assert_nonzero "restore refuses a restarting core"
	assert_out_contains "running/restarting refusal is named" "core is running"
}

test_paused_writer_blocks_backup() {
	local out
	new_scenario
	make_volume hermes-home
	rm -f "$SCENARIO/core-running"
	mkdir -p "$SCENARIO/paused-mounts" "$SCENARIO/mount-json"
	printf 'cid-paused-writer\n' >>"$SCENARIO/paused-mounts/testproj_hermes-home"
	printf '[{"Id":"cid-paused-writer","Mounts":[{"Type":"volume","Name":"testproj_hermes-home","RW":true}]}]\n' \
		>"$SCENARIO/mount-json/cid-paused-writer"
	out="$TMP/paused-writer.tar.gz"
	run_backup --project testproj --out "$out"
	assert_nonzero "backup refuses a paused read-write container"
	assert_out_contains "paused writer refusal is named" "mounted read-write"
	[[ ! -e "$out" ]] && pass || fail "no archive is written when a paused writer holds the volume"
}

test_paused_reader_blocks_restore() {
	local out
	new_scenario
	make_volume hermes-home
	out="$TMP/paused-reader.tar.gz"
	run_backup --project testproj --out "$out"
	rm -f "$SCENARIO/core-running"
	mkdir -p "$SCENARIO/paused-mounts" "$SCENARIO/mount-json"
	printf 'cid-paused-reader\n' >>"$SCENARIO/paused-mounts/testproj_hermes-home"
	printf '[{"Id":"cid-paused-reader","Mounts":[{"Type":"volume","Name":"testproj_hermes-home","RW":false}]}]\n' \
		>"$SCENARIO/mount-json/cid-paused-reader"
	run_backup --project testproj --restore "$out" --volume hermes-home
	assert_nonzero "restore refuses a paused read-only container"
	assert_out_contains "paused reader refusal is named" "mounted by a running container"
	[[ ! -e "$SCENARIO/restored" ]] && pass || fail "restore must not touch a volume mounted by a paused reader"
}

run_test() {
	local name=$1
	printf '== %s\n' "$name"
	"$name"
}

run_test test_help
run_test test_backup_stops_and_restarts_core
run_test test_no_stop_leaves_core_running
run_test test_stopped_core_is_not_started
run_test test_existing_archive_is_refused_before_stopping_core
run_test test_missing_volume_fails_and_restarts_core
run_test test_include_legacy_is_read_only_and_complete
run_test test_include_legacy_skips_missing_volumes
run_test test_age_archive
run_test test_age_suffix_is_required
run_test test_age_without_recipient_is_refused
run_test test_restore_refuses_a_running_core
run_test test_restore_writes_the_volume_and_permissions
run_test test_restore_removes_stale_files
run_test test_restore_rolls_back_a_mid_swap_failure
run_test test_restore_refuses_a_foreign_volume_writer
run_test test_backup_fails_closed_when_compose_ps_fails
run_test test_backup_fails_closed_when_docker_ps_fails
run_test test_restore_legacy_volume_uses_assistant_owner_from_env_file
run_test test_restore_legacy_volume_uses_process_env_owner
run_test test_restore_accepts_a_full_docker_volume_name
run_test test_corrupt_snapshot_fails_without_an_archive
run_test test_age_restore_requires_an_identity
run_test test_corrupt_restore_leaves_existing_files_untouched
run_test test_include_legacy_stops_and_restarts_running_assistant
run_test test_read_only_mount_does_not_block_legacy_backup
run_test test_read_write_mount_blocks_backup_even_with_no_stop
run_test test_uninspectable_writer_fails_closed
run_test test_read_only_mount_blocks_restore
run_test test_restore_refuses_a_parked_previous_tree
run_test test_restore_refuses_restarting_core
run_test test_paused_writer_blocks_backup
run_test test_paused_reader_blocks_restore

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]
