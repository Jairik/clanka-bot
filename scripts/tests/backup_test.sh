#!/usr/bin/env bash
# Black-box tests for scripts/backup.sh.
#
# Docker and age are scripted doubles on PATH; tar is real. Volumes are plain
# directories under the scenario so the tests can assert that a backup mounts
# the source read-only, that a restore writes the expected ownership/mode
# commands, and that legacy volumes are never mutated.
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

PASS=0
FAIL=0
STATUS=0
OUT=""
SCENARIO=""
SECRET="backup-secret-value-0123456789"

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

assert_archive_contains() {
	local desc=$1 path=$2 needle=$3
	if tar -tzf "$path" 2>/dev/null | grep -qF -- "$needle"; then pass; else fail "$desc: archive lacks '$needle'"; fi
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
	if [[ "$cmdstr" == *"tar -xzf - -C"* ]]; then
		mkdir -p "$vdir"
		stdin_file="$(mktemp "$dir/stdin.XXXXXX")"
		cat >"$stdin_file"
		stage="$vdir/.clanka-restore.stub"
		rm -rf "$stage"
		mkdir -p "$stage"
		if ! tar -xzf "$stdin_file" -C "$stage"; then
			rm -rf "$stage" "$stdin_file"
			exit 2
		fi
		rm -f "$stdin_file"
		for entry in "$stage"/* "$stage"/.[!.]* "$stage"/..?*; do
			[[ -e "$entry" || -L "$entry" ]] || continue
			base="$(basename "$entry")"
			rm -rf "$vdir/$base"
			mv "$entry" "$vdir/$base"
		done
		rmdir "$stage"
		printf '%s\n' "$cmdstr" >"$dir/restore-cmd"
		echo "chown -R 10000:10000 /data" >>"$dir/restore-actions"
		if [[ -f "$vdir/.env" ]]; then
			chmod 600 "$vdir/.env"
			echo 600 >"$dir/env-mode"
		else
			echo missing >"$dir/env-mode"
		fi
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
}

write_stubs

new_scenario() {
	SCENARIO="$(mktemp -d "$TMP/scenario.XXXXXX")"
	mkdir -p "$SCENARIO/volumes"
	: >"$SCENARIO/calls"
	: >"$SCENARIO/lifecycle"
	: >"$SCENARIO/core-running"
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
}

make_volume() {
	local name=$1
	mkdir -p "$SCENARIO/volumes/testproj_$name"
	printf 'marker for %s\n' "$name" >"$SCENARIO/volumes/testproj_$name/marker.txt"
}

run_backup() {
	OUT="$(mktemp "$TMP/output.XXXXXX")"
	STATUS=0
	(
		export PATH="$STUB_BIN:$PATH"
		export STUB_DIR="$SCENARIO"
		bash "$BACKUP_SRC" "$@"
	) >"$OUT" 2>&1 || STATUS=$?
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
	local out before
	new_scenario
	make_volume hermes-home
	printf 'SECRET=%s\n' "$SECRET" >"$SCENARIO/volumes/testproj_hermes-home/.env"
	out="$TMP/restore.tar.gz"
	run_backup --project testproj --out "$out"
	assert_status 0 "source backup succeeds"
	rm -f "$SCENARIO/core-running"
	before="$(find "$SCENARIO/volumes/testproj_hermes-home" -type f -exec sha256sum {} + | sort)"
	rm -rf "$SCENARIO/volumes/testproj_hermes-home"
	: >"$SCENARIO/calls"
	run_backup --project testproj --restore "$out" --volume hermes-home
	assert_status 0 "restore succeeds"
	[[ -f "$SCENARIO/volumes/testproj_hermes-home/marker.txt" ]] && pass || fail "the marker was not restored"
	[[ -f "$SCENARIO/restored" ]] && pass || fail "the restore container did not run"
	[[ "$(cat "$SCENARIO/env-mode" 2>/dev/null)" == "600" ]] && pass || fail "/data/.env was not mode 0600"
	assert_calls_contains "restore extracts into the target volume" "testproj_hermes-home:/data"
	assert_calls_contains "restore chowns to the hermes user" "chown -R 10000:10000"
	assert_calls_contains "restore forces the durable env mode" "chmod 0600"
	assert_out_not_contains "restore does not print the secret" "$SECRET"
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
run_test test_restore_accepts_a_full_docker_volume_name
run_test test_corrupt_snapshot_fails_without_an_archive
run_test test_age_restore_requires_an_identity
run_test test_corrupt_restore_leaves_existing_files_untouched
run_test test_include_legacy_stops_and_restarts_running_assistant
run_test test_restore_refuses_restarting_core

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" -eq 0 ]]
