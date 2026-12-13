#!/usr/bin/env bash
# Check the deployment conventions the stack relies on:
#   - every service builds locally so it has a
#     clanka/<service>:${CLANKA_TAG_<SERVICE>:-${GIT_SHA:-dev}} image (upstream
#     images are wrapped in a small Dockerfile); deploy.sh sets the per-service
#     tag to the content key so an unchanged service is not recreated
#   - every service restarts unless stopped
#   - every service has a health check, and no health check calls the internet
#   - a locally built ML service downloads model weights before its first
#     COPY of application code (so code edits do not bust the weights layer)
#   - every service that only computes or serves content drops all Linux
#     capabilities, refuses privilege gain and caps its PIDs at 256; soloist is
#     out of scope for that block and dashboard-web cannot drop capabilities,
#     so both are explicit exceptions
#   - the Hermes core (T-05) is the one container with terminal and file
#     toolsets: it mounts only its two named volumes, has no host bind, Docker
#     socket, D-Bus, Pulse socket or device, publishes only loopback ports,
#     joins only the five core networks, and receives no other service's
#     credential
#   - Firecrawl (web_extract only) publishes no host port, and core never
#     depends on it: extract is runtime-optional like web_search
#   - the voice bridge publishes zero host ports (both its networks stay
#     internal: true); /mcp stays on :8788 on core-voice and /busy stays
#     container-loopback only (127.0.0.1:8789) for deploy-watch docker exec
#
# The compose file is expected to keep the flat layout used here: top-level
# `services:` with two-space service keys. Keys may carry a trailing comment.
# The script only reads files; it does not need Docker, so `make check` also
# works before the stack is built.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="${COMPOSE_FILE:-$ROOT/docker-compose.yml}"
ML_SERVICES="wakeword stt tts embed"
# Services that need no capability and no privilege gain. assistant handles
# untrusted text but still needs none; it keeps its system D-Bus mount for BLE.
HARDENED_SERVICES="assistant embed wakeword stt tts web-search hermes core voice lights firecrawl-api firecrawl-playwright firecrawl-redis"
# Only these services may mount the host BlueZ system bus. The legacy assistant
# keeps it until cutover; lights is the one new-stack owner. Everything else
# (core, voice, model services) must stay off it.
DBUS_SERVICES="assistant lights"
DBUS_MOUNT="/run/dbus/system_bus_socket"
# Soloist is out of scope for #241's cap_drop/pids_limit block, but its existing
# no-new-privileges is still a documented convention and is enforced here.
# Host networking is not a Linux capability, and it runs as the host UID.
#
# Firecrawl's RabbitMQ and Postgres images start as root to chown their data
# directory and then setuid/setgid to the service user, so cap_drop ALL makes
# first boot fail. They still set no-new-privileges; redis, api and playwright
# tolerate the full hardened block.
NNP_ONLY_SERVICES="soloist firecrawl-rabbitmq firecrawl-postgres"
# The one full exception: nginx's root master needs CAP_CHOWN to chown
# /var/cache/nginx and CAP_SETUID/CAP_SETGID to drop workers to uid 101, so
# cap_drop: ALL makes it exit. A new service must join a list on purpose.
FULLY_EXEMPT_SERVICES="dashboard-web"

# T-05: the core is the agent sandbox. These are the only mounts, networks and
# environment names allowed on it. A core network is also the only sibling link
# its peers may join; reservations are checked below.
CORE_SERVICE="core"
CORE_VOLUMES="hermes-home:/opt/data
hermes-workspace:/workspace"
CORE_NETWORKS="core-egress core-search core-extract core-voice core-lights"
CORE_ENV_ALLOWED="API_SERVER_ENABLED API_SERVER_HOST API_SERVER_PORT API_SERVER_KEY VOICE_MCP_TOKEN CLANKA_GITHUB_MCP_ENABLED CLANKA_GITHUB_MCP_TOKEN CLANKA_LIGHTS_ENABLED LIGHTS_MCP_TOKEN CLANKA_SPOTIFY_ENABLED CLANKA_SPOTIFY_CLIENT_ID CLANKA_SPOTIFY_REDIRECT_URI CLANKA_SPOTIFY_DEVICE_NAME CLANKA_NTFY_ENABLED CLANKA_NTFY_TOPIC CLANKA_NTFY_SERVER_URL CLANKA_NTFY_TOKEN CLANKA_NTFY_PUBLISH_TOPIC CLANKA_NTFY_ALLOWED_USERS CLANKA_NTFY_HOME_CHANNEL CLANKA_NTFY_MARKDOWN OPENCODE_GO_API_KEY SEARXNG_URL FIRECRAWL_API_URL HERMES_WRITE_SAFE_ROOT HERMES_DASHBOARD_BASIC_AUTH_USERNAME HERMES_DASHBOARD_BASIC_AUTH_PASSWORD HERMES_DASHBOARD_BASIC_AUTH_SECRET CLANKA_CORE_WEBAPP_PUBLIC_URL HERMES_DASHBOARD_FILES_ROOT TZ"
# Credentials that must stay with the service that owns them. The API and
# Webapp credentials are separate by design: voice gets the API key through
# VOICE_HERMES_API_KEY, never through a second core environment entry.
CORE_ONLY_ENV="OPENCODE_GO_API_KEY CLANKA_CORE_API_KEY CLANKA_CORE_WEBAPP_USERNAME CLANKA_CORE_WEBAPP_PASSWORD CLANKA_CORE_WEBAPP_SECRET CLANKA_GITHUB_MCP_TOKEN CLANKA_NTFY_TOKEN CLANKA_SPOTIFY_CLIENT_ID"
SHARED_ENV_RESERVATIONS="LIGHTS_MCP_TOKEN:core,lights VOICE_MCP_TOKEN:core,voice"
VOICE_SERVICE="voice"
VOICE_MCP_PORT=8788

FAILURES=0
WARNINGS=0

fail() {
	printf 'check: FAIL: %s\n' "$*" >&2
	FAILURES=$((FAILURES + 1))
}

warn() {
	printf 'check: WARN: %s\n' "$*" >&2
	WARNINGS=$((WARNINGS + 1))
}

service_names() {
	awk '
		/^services:[[:space:]]*(#.*)?$/ { in_services=1; next }
		in_services && /^[^[:space:]#]/ { in_services=0 }
		in_services && /^  [A-Za-z0-9_.-]+:[[:space:]]*(#.*)?$/ {
			name=$0
			sub(/^  /, "", name)
			sub(/:.*/, "", name)
			print name
		}
	' "$COMPOSE_FILE"
}

service_block() {
	awk -v svc="$1" '
		/^  [A-Za-z0-9_.-]+:[[:space:]]*(#.*)?$/ {
			name=$0
			sub(/^  /, "", name)
			sub(/:.*/, "", name)
			inside=(name == svc)
			next
		}
		inside { print }
	' "$COMPOSE_FILE"
}

healthcheck_block() {
	awk '
		/^    healthcheck:[[:space:]]*(#.*)?$/ { in_health=1; next }
		in_health && /^    [A-Za-z0-9_.-]+:/ { in_health=0 }
		in_health { print }
	' <<<"$1"
}

# YAML block-list items under a service key, one per line. Stop at any sibling
# key, including one that carries a trailing comment, so a later list cannot be
# credited to an earlier key.
#   list_items security_opt "<service block>"
list_items() {
	local key=$1 block=$2
	awk -v key="$key" '
		$0 ~ "^    " key ":[[:space:]]*(#.*)?$" { inside=1; next }
		inside && /^    [A-Za-z0-9_.-]+:/ { inside=0 }
		inside && /^[[:space:]]+-[[:space:]]*/ {
			sub(/^[[:space:]]+-[[:space:]]*/, "")
			sub(/[[:space:]]+#.*$/, "")
			sub(/[[:space:]]+$/, "")
			print
		}
	' <<<"$block"
}

# Count the service-level occurrences of a key, with or without a comment.
key_count() {
	local key=$1 block=$2
	grep -cE "^    $key:" <<<"$block" || true
}

# First value for a service-level key, without its optional trailing comment.
key_value() {
	local key=$1 block=$2
	awk -v key="$key" '
		$0 ~ "^    " key ":" {
			sub("^    " key ":[[:space:]]*", "")
			sub(/[[:space:]]+#.*$/, "")
			sub(/[[:space:]]+$/, "")
			print
			exit
		}
	' <<<"$block"
}

# One line for a list, so an override or duplicate entry is visible in a message.
join_items() {
	list_items "$1" "$2" | awk 'NR > 1 { printf " " } { printf "%s", $0 }'
}

# List items with the YAML quotes stripped, for comparisons.
list_values() {
	list_items "$1" "$2" | sed -e 's/^"//' -e 's/"$//'
}

unquote() {
	local value=$1
	value="${value#\"}"
	value="${value%\"}"
	value="${value#\'}"
	value="${value%\'}"
	printf '%s' "$value"
}

# `networks:` is inline for the services here, but accept the block-list form
# too so a later edit cannot hide a membership from the policy check.
network_names() {
	local block=$1 inline
	inline="$(key_value networks "$block")"
	if [[ -n "$inline" ]]; then
		inline="${inline#\[}"
		inline="${inline%\]}"
		tr ',' '\n' <<<"$inline" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' | sed '/^$/d'
		return
	fi
	list_values networks "$block"
}

# Service environment keys across block-mapping (quoted or unquoted), block-list
# (`- KEY=val`) and single- or multi-line flow (`["KEY=val"]` / `{KEY: val}`)
# forms. Values are never printed or stored so no secret leaks into checker output.
environment_keys() {
	awk '
		function emit_key(k) {
			gsub(/^[[:space:]]+|[[:space:]]+$/, "", k)
			gsub(/^["'\'']|["'\'']$/, "", k)
			if (k ~ /^[A-Za-z_][A-Za-z0-9_]*$/) print k
		}
		function parse_flow_list(chunk,    n, i, item) {
			n=split(chunk, parts, ",")
			for (i=1; i<=n; i++) {
				item=parts[i]
				gsub(/^[[:space:]]+|[[:space:]]+$/, "", item)
				gsub(/^["'\'']|["'\'']$/, "", item)
				sub(/=.*/, "", item)
				emit_key(item)
			}
		}
		function parse_flow_map(chunk,    n, i, item) {
			n=split(chunk, parts, ",")
			for (i=1; i<=n; i++) {
				item=parts[i]
				sub(/:.*/, "", item)
				emit_key(item)
			}
		}
		flow == "list" {
			line=$0
			sub(/[[:space:]]*#.*$/, "", line)
			if (index(line, "]") > 0) {
				sub(/\].*$/, "", line)
				parse_flow_list(line)
				flow=""
			} else {
				parse_flow_list(line)
			}
			next
		}
		flow == "map" {
			line=$0
			sub(/[[:space:]]*#.*$/, "", line)
			if (index(line, "}") > 0) {
				sub(/\}.*$/, "", line)
				parse_flow_map(line)
				flow=""
			} else {
				parse_flow_map(line)
			}
			next
		}
		/^    environment:[[:space:]]*\[/ {
			line=$0
			sub(/^    environment:[[:space:]]*\[/, "", line)
			sub(/[[:space:]]*#.*$/, "", line)
			if (index(line, "]") > 0) {
				sub(/\].*$/, "", line)
				parse_flow_list(line)
			} else {
				parse_flow_list(line)
				flow="list"
			}
			next
		}
		/^    environment:[[:space:]]*\{/ {
			line=$0
			sub(/^    environment:[[:space:]]*\{/, "", line)
			sub(/[[:space:]]*#.*$/, "", line)
			if (index(line, "}") > 0) {
				sub(/\}.*$/, "", line)
				parse_flow_map(line)
			} else {
				parse_flow_map(line)
				flow="map"
			}
			next
		}
		/^    environment:[[:space:]]*(#.*)?$/ { inside=1; next }
		inside && /^    [A-Za-z0-9_."'\''-]+:/ { inside=0 }
		inside && /^      -[[:space:]]+/ {
			line=$0
			sub(/^      -[[:space:]]+/, "", line)
			sub(/[[:space:]]+#.*$/, "", line)
			gsub(/^["'\'']|["'\'']$/, "", line)
			sub(/=.*/, "", line)
			emit_key(line)
			next
		}
		inside && /^      ["'\'']?[A-Za-z_][A-Za-z0-9_]*["'\'']?[[:space:]]*:/ {
			line=$0
			sub(/^      /, "", line)
			sub(/[[:space:]]*:.*/, "", line)
			emit_key(line)
		}
	' <<<"$1"
}

environment_value() {
	local key=$1 block=$2
	awk -v key="$key" '
		/^    environment:[[:space:]]*(#.*)?$/ { inside=1; next }
		inside && /^    [A-Za-z0-9_."'\''-]+:/ { inside=0 }
		inside && $0 ~ "^      -[[:space:]]+[\"'\'']?" key "=" {
			line=$0
			sub(/^      -[[:space:]]+/, "", line)
			sub(/[[:space:]]+#.*$/, "", line)
			gsub(/^["'\'']|["'\'']$/, "", line)
			sub("^" key "=", "", line)
			print line
			exit
		}
		inside && $0 ~ "^      [\"'\'']?" key "[\"'\'']?[[:space:]]*:" {
			sub("^      [\"'\'']?" key "[\"'\'']?[[:space:]]*:[[:space:]]*", "")
			sub(/[[:space:]]+#.*$/, "")
			sub(/[[:space:]]+$/, "")
			print
			exit
		}
	' <<<"$block"
}

environment_has_key() {
	environment_keys "$2" | awk -v key="$1" '$0 == key { found=1 } END { exit(found ? 0 : 1) }'
}

check_no_new_privileges() {
	local svc=$1 block=$2 count opt
	count="$(key_count security_opt "$block")"
	if [[ "$count" -ne 1 ]]; then
		fail "$svc: security_opt must include no-new-privileges:true exactly once (found $count key(s))"
		return
	fi
	opt="$(join_items security_opt "$block")"
	if [[ "$opt" != "no-new-privileges:true" ]]; then
		fail "$svc: security_opt must include no-new-privileges:true and no override (found '${opt:-none}')"
	fi
}

check_privileges() {
	local svc=$1 block=$2 count drops pids
	check_no_new_privileges "$svc" "$block"

	# cap_add re-adds a capability on top of cap_drop: ALL; privileged grants
	# the whole set. Hardened services must do neither.
	if [[ "$(key_count cap_add "$block")" -ne 0 ]]; then
		fail "$svc: cap_add is not allowed on a hardened service; document an exception instead"
	fi
	if [[ "$(key_count privileged "$block")" -ne 0 ]]; then
		fail "$svc: privileged is not allowed on a hardened service"
	fi

	count="$(key_count cap_drop "$block")"
	drops="$(join_items cap_drop "$block")"
	if [[ "$count" -ne 1 || "$drops" != "ALL" ]]; then
		fail "$svc: cap_drop must include ALL and nothing else exactly once (found $count key(s): '${drops:-none}')"
	fi

	count="$(key_count pids_limit "$block")"
	if [[ "$count" -eq 0 ]]; then
		fail "$svc: pids_limit is required (must be exactly 256; 0 and -1 mean unlimited in Docker)"
	elif [[ "$count" -ne 1 ]]; then
		fail "$svc: pids_limit must appear exactly once (found $count keys)"
	else
		pids="$(key_value pids_limit "$block")"
		if [[ "$pids" != "256" ]]; then
			fail "$svc: pids_limit must be 256, not '${pids:-none}' (0 and -1 mean unlimited in Docker)"
		fi
	fi
}

build_context() {
	local block=$1 short
	# Inline form, with an optional trailing comment on the key or the value.
	short="$(awk '
		/^    build:/ {
			sub(/^    build:[[:space:]]*/, "")
			sub(/[[:space:]]+#.*$/, "")
			sub(/[[:space:]]+$/, "")
			if ($0 != "") print
			exit
		}
	' <<<"$block")"
	if [[ -n "$short" ]]; then
		printf '%s\n' "$short"
		return
	fi
	awk '
		/^    build:[[:space:]]*(#.*)?$/ { in_build=1; next }
		in_build && /^    [A-Za-z0-9_.-]+:/ { in_build=0 }
		in_build && /^[[:space:]]+context:/ {
			sub(/^[[:space:]]+context:[[:space:]]*/, "")
			sub(/[[:space:]]+#.*$/, "")
			sub(/[[:space:]]+$/, "")
			print
			exit
		}
	' <<<"$block"
}

dockerfile_name() {
	awk '
		/^    build:[[:space:]]*(#.*)?$/ { in_build=1; next }
		in_build && /^    [A-Za-z0-9_.-]+:/ { in_build=0 }
		in_build && /^[[:space:]]+dockerfile:/ {
			sub(/^[[:space:]]+dockerfile:[[:space:]]*/, "")
			sub(/[[:space:]]+#.*$/, "")
			sub(/[[:space:]]+$/, "")
			print
			exit
		}
	' <<<"$1"
}

check_health_urls() {
	local svc=$1 block=$2 health url host
	health="$(healthcheck_block "$block")"
	while IFS= read -r url; do
		[[ -n "$url" ]] || continue
		host=""
		if [[ "$url" =~ ^https?://(\[[^]]+\]|[^/:]+) ]]; then
			host="${BASH_REMATCH[1]}"
		fi
		case "$host" in
		localhost | 127.0.0.1 | "[::1]") ;;
		*) fail "$svc: health check must not depend on the internet ($url)" ;;
		esac
	done < <(grep -oE 'https?://[^"'"'"' ]+' <<<"$health" || true)
}

check_weights_layer() {
	local svc=$1 dockerfile=$2 code_line weights_line
	# First COPY that ships application code: ignore dependency manifests and
	# weights copied in from another stage/directory.
	code_line="$(awk '
		BEGIN { IGNORECASE=1 }
		/^[[:space:]]*COPY[[:space:]]/ {
			if ($0 ~ /--from=/) next
			if ($0 ~ /(requirements[^[:space:]]*\.txt|pyproject\.toml|uv\.lock|poetry\.lock|package(-lock)?\.json|go\.(mod|sum)|prefetch\.py)/) next
			if ($0 ~ /(^|[[:space:]\/])(models|weights)\//) next
			print NR
			exit
		}
	' "$dockerfile")"
	weights_line="$(awk '
		BEGIN { IGNORECASE=1 }
		/^[[:space:]]*RUN[[:space:]]/ && /(snapshot_download|hf_hub_download|from_pretrained|SentenceTransformer\(|prefetch\.py|\/models|--weights|weights\/|wget[^#]*model|curl[^#]*model|ollama[[:space:]]+pull)/ {
			print NR
			exit
		}
	' "$dockerfile")"

	if [[ -z "$weights_line" ]]; then
		warn "$svc: no model-weights layer detected in $dockerfile; verify weights are baked before code COPY"
		return
	fi
	if [[ -n "$code_line" ]] && ((weights_line > code_line)); then
		fail "$svc: weights layer (line $weights_line) must come before the first code COPY (line $code_line) in $dockerfile"
	fi
}

check_service() {
	local svc=$1 block want var context dockerfile dfile
	block="$(service_block "$svc")"
	var="CLANKA_TAG_$(tr 'a-z-' 'A-Z_' <<<"$svc")"
	want='clanka/'"$svc"':${'"$var"':-${GIT_SHA:-dev}}'

	if ! grep -qF -- "image: $want" <<<"$block"; then
		fail "$svc: image must be $want"
	fi

	# Every service builds locally so its SHA tag exists for rollback. An
	# upstream image (for example openWakeWord) is wrapped in a small Dockerfile.
	context="$(build_context "$block")"
	if [[ -z "$context" ]]; then
		fail "$svc: build context is required so clanka/$svc:<sha> exists for rollback"
	fi

	if ! grep -qE '^    restart:[[:space:]]*unless-stopped[[:space:]]*(#.*)?$' <<<"$block"; then
		fail "$svc: restart must be unless-stopped"
	fi
	case " $HARDENED_SERVICES " in
	*" $svc "*)
		check_privileges "$svc" "$block"
		;;
	*)
		case " $NNP_ONLY_SERVICES " in
		*" $svc "*) check_no_new_privileges "$svc" "$block" ;;
		*)
			case " $FULLY_EXEMPT_SERVICES " in
			*" $svc "*) ;;
			*) fail "$svc: add it to HARDENED_SERVICES, NNP_ONLY_SERVICES or FULLY_EXEMPT_SERVICES in scripts/check-compose.sh with a reason" ;;
			esac
			;;
		esac
		;;
	esac
	if ! grep -qE '^    healthcheck:[[:space:]]*(#.*)?$' <<<"$block"; then
		fail "$svc: healthcheck is required"
		return
	fi
	if ! grep -qE '^[[:space:]]+test:' <<<"$(healthcheck_block "$block")"; then
		fail "$svc: healthcheck needs a test command"
	fi
	check_health_urls "$svc" "$block"
	if [[ "$svc" == "assistant" ]]; then
		check_assistant_search_dependency "$block"
	fi

	if [[ -z "$context" ]]; then
		return
	fi
	[[ "$context" == /* ]] || context="$ROOT/$context"
	dfile="$(dockerfile_name "$block")"
	[[ -n "$dfile" ]] || dfile="Dockerfile"
	dockerfile="$context/$dfile"
	if [[ ! -f "$dockerfile" ]]; then
		fail "$svc: build context $context has no $dfile"
		return
	fi

	case " $ML_SERVICES " in
	*" $svc "*) check_weights_layer "$svc" "$dockerfile" ;;
	esac
}

# The depends_on sub-block of a service (long form), one line per indented
# entry. Stop at the next service-level or sibling key so later blocks are not
# credited to depends_on.
depends_on_block() {
	awk '
		/^    depends_on:[[:space:]]*(#.*)?$/ { in_dep=1; next }
		in_dep && /^    [A-Za-z0-9_.-]+:/ { in_dep=0 }
		in_dep { print }
	' <<<"$1"
}

# web-search is an Agent-only, runtime-optional Tool (web.search). The runtime
# already fails that Tool cleanly when SearXNG is down, so gating the assistant
# on its health would block the whole stack on an optional service. A
# copy-paste that reintroduces the dependency must fail the check.
check_assistant_search_dependency() {
	local block=$1 dep
	dep="$(depends_on_block "$block")"
	if grep -qE '^[[:space:]]*web-search[[:space:]]*(:|[[:space:]#])' <<<"$dep"; then
		fail "assistant: web-search must not be a depends_on entry; it is an Agent-only, runtime-optional Tool (web.search) that fails cleanly when SearXNG is unhealthy. Drop it so an unhealthy SearXNG no longer blocks the assistant"
	fi
}

# Firecrawl backs web_extract, which is optional at runtime: core must start
# and serve the Fast path, timers and Webapp even when the extract stack is
# down. It is also private to the core-extract link, so no host port may expose
# it. Redis/rabbitmq/postgres must never leave extract-backend either.
check_firecrawl_isolation() {
	local svc block dep nets port_count
	while IFS= read -r svc; do
		[[ -n "$svc" ]] || continue
		case "$svc" in
		firecrawl-*) ;;
		*) continue ;;
		esac
		block="$(service_block "$svc")"
		port_count="$(key_count ports "$block")"
		if [[ "$port_count" -ne 0 ]]; then
			fail "$svc: must publish no host ports; Firecrawl is reached only on core-extract/extract-backend"
		fi
		# Firecrawl parses untrusted pages. rabbitmq and postgres are NNP_ONLY
		# (their entrypoints need root to chown), so check_privileges does not
		# cover them; these host escapes are refused for every firecrawl-*
		# service here instead. network_mode: host would bypass every network
		# rule above while exposing the unauthenticated API on the LAN.
		for key in privileged cap_add network_mode pid ipc userns_mode devices volumes_from; do
			if [[ "$(key_count "$key" "$block")" -ne 0 ]]; then
				fail "$svc: $key is not allowed on a Firecrawl service"
			fi
		done
		case "$svc" in
		firecrawl-redis | firecrawl-rabbitmq | firecrawl-postgres)
			nets="$(network_names "$block")"
			if [[ "$nets" != "extract-backend" ]]; then
				fail "$svc: must join only extract-backend; the queue and database never touch core-extract or an egress bridge"
			fi
			;;
		esac
	done < <(service_names)

	block="$(service_block "$CORE_SERVICE")"
	[[ -n "$block" ]] || return
	dep="$(depends_on_block "$block")"
	if grep -qE '^[[:space:]]*firecrawl-' <<<"$dep"; then
		fail "core: Firecrawl must not be a depends_on entry; web_extract is runtime-optional and an unhealthy extract stack must not block the core"
	fi
	nets="$(network_names "$block")"
	if grep -qx 'extract-backend' <<<"$nets" || grep -qx 'extract-egress' <<<"$nets"; then
		fail "core: must not join Firecrawl's extract-backend or extract-egress networks; only the internal core-extract link is allowed"
	fi
}

# The BlueZ system bus is a host trust boundary, not a Bluetooth-only socket.
# Exactly one staged service may own it, and the legacy assistant may keep it
# until cutover. Any other mount is a copy-paste mistake that would widen every
# service's host access.
check_dbus_mounts() {
	local svc block count dbus_path_hits
	while IFS= read -r svc; do
		[[ -n "$svc" ]] || continue
		block="$(service_block "$svc")"
		count="$(grep -cF -- "$DBUS_MOUNT" <<<"$block" || true)"
		# Catch short-form (`- /run/dbus:...`), block long-syntax (`source: /run/dbus`),
		# and inline/multi-line flow (`volumes: [{type: bind, source: /run/dbus, ...}]`).
		# Put `]` first in POSIX ERE bracket expressions so it is matched literally.
		dbus_path_hits="$(grep -vE '^[[:space:]]*#' <<<"$block" | grep -cE '(^|[][[:space:]:"'\'',{}])(/var)?/run/dbus(/|:|$|[][:space:]"'\'',{}])' || true)"
		if [[ "$count" -eq 0 && "$dbus_path_hits" -eq 0 ]]; then
			continue
		fi
		case " $DBUS_SERVICES " in
		*" $svc "*)
			if [[ "$count" -ne 1 || "$dbus_path_hits" -ne 1 ]]; then
				fail "$svc: the BlueZ system-bus mount may appear exactly once as $DBUS_MOUNT (found $count exact, $dbus_path_hits total)"
			fi
			;;
		*) fail "$svc: the BlueZ system-bus mount is reserved for $DBUS_SERVICES; do not widen host access" ;;
		esac
	done < <(service_names)

	local lights
	lights="$(service_block lights)"
	if [[ -n "$lights" ]] && ! grep -qF -- "$DBUS_MOUNT" <<<"$lights"; then
		fail "lights: the resident BLE service must mount the BlueZ system bus"
	fi
}

# Reject YAML merge keys (`<<:`) anywhere in the Compose file and `extends:` on
# any service: this checker is source-level and offline, so implicit inheritance
# could smuggle devices, host binds, volume driver_opts or credentials past it.
check_no_compose_inheritance() {
	if grep -qE '^[[:space:]]*<<[[:space:]]*:' < <(grep -vE '^[[:space:]]*#' "$COMPOSE_FILE"); then
		fail "compose: YAML merge keys (<<:) are not allowed; keep security settings explicit"
	fi
	local svc block
	while IFS= read -r svc; do
		[[ -n "$svc" ]] || continue
		block="$(service_block "$svc")"
		if [[ "$(key_count extends "$block")" -ne 0 ]]; then
			fail "$svc: extends is not allowed; keep security settings explicit"
		fi
	done < <(service_names)
}

# T-05: the core is the one container that carries terminal and file toolsets,
# so its Compose boundary is the sandbox. Missing core is left to the real
# compose file; the fixtures here often exercise one service at a time.
check_core_isolation() {
	local block key target volumes sorted_want networks ports value envkey
	block="$(service_block "$CORE_SERVICE")"
	if [[ -z "$block" ]]; then
		return
	fi

	# Host features that would step outside the container: the Docker socket,
	# a host PID/IPC/UTS namespace, a device, cgroup rules, sysctls, develop
	# bind watches, another container's mounts, or a secret/config/env import.
	# Capabilities are checked for every hardened service by check_privileges.
	for key in privileged cap_add network_mode pid ipc uts userns_mode cgroup \
		cgroup_parent devices device_cgroup_rules sysctls develop group_add \
		volumes_from env_file secrets configs extends; do
		if [[ "$(key_count "$key" "$block")" -ne 0 ]]; then
			fail "core: $key is not allowed; the container is the sandbox"
		fi
	done

	# Exactly the durable home and the separate tool workspace. A host bind, a
	# Docker socket, the BlueZ system bus or the Pulse socket is a policy
	# failure, not an operator preference.
	volumes="$(list_values volumes "$block" | sort)"
	sorted_want="$(printf '%s\n' "$CORE_VOLUMES" | sort)"
	if [[ "$volumes" != "$sorted_want" ]]; then
		fail "core: volumes must be exactly hermes-home:/opt/data and hermes-workspace:/workspace (found '$(tr '\n' ' ' <<<"$volumes")')"
	fi

	# Least privilege beyond the shared hardened block. The image's hermes user
	# is 10000:10000; init and a read-only root keep the runtime filesystem
	# disposable while the two named volumes carry durable state.
	for key in init read_only; do
		if ! grep -qE "^    $key:[[:space:]]*true[[:space:]]*(#.*)?$" <<<"$block"; then
			fail "core: $key must be true"
		fi
	done
	if [[ "$(unquote "$(key_value user "$block")")" != "10000:10000" ]]; then
		fail "core: user must be 10000:10000 (the image's unprivileged hermes user)"
	fi

	# Both host publications are loopback-only, and no extra ports are published.
	# A 0.0.0.0 or bare port would expose the API/Webapp to the LAN; the tailnet
	# route is tailscale serve.
	ports="$(list_values ports "$block")"
	if [[ -z "$ports" ]]; then
		fail "core: loopback publications for the API (:8642) and Webapp (:9120) are required"
	fi
	local port_count=0
	while IFS= read -r value; do
		[[ -n "$value" ]] || continue
		port_count=$((port_count + 1))
		if [[ "$value" != 127.0.0.1:* ]]; then
			fail "core: host publication must bind 127.0.0.1, found '$value'"
		fi
		case "$value" in
		*:8642 | *:9120) ;;
		*) fail "core: unexpected host publication '$value'; only API (:8642) and Webapp (:9120) may be published" ;;
		esac
	done <<<"$ports"
	if ((port_count != 2)); then
		fail "core: must publish exactly the two loopback ports (:8642 and :9120), found $port_count"
	fi
	for target in 8642 9120; do
		if ! grep -qE ":$target\"?$" <<<"$ports"; then
			fail "core: missing loopback publication for container port $target"
		fi
	done

	# Minimal private network membership: the egress bridge plus the four
	# service links. Joining default would also reach the legacy assistant and
	# model services.
	networks="$(network_names "$block" | sort)"
	sorted_want="$(printf '%s\n' $CORE_NETWORKS | sort)"
	if [[ "$networks" != "$sorted_want" ]]; then
		fail "core: networks must be exactly '$CORE_NETWORKS' (found '$(tr '\n' ' ' <<<"$networks")')"
	fi

	# Credential boundary: every environment name is deliberate. The legacy
	# service credentials never enter this container.
	while IFS= read -r envkey; do
		[[ -n "$envkey" ]] || continue
		case " $CORE_ENV_ALLOWED " in
		*" $envkey "*) ;;
		*) fail "core: environment key $envkey is not allowed; keep the credential with the service that owns it" ;;
		esac
	done < <(environment_keys "$block")

	# Preserve the T-03 Webapp behavior verified over HTTPS: the origin is
	# provisioned from Compose, the stock sign-in credentials are mapped, and
	# the Files panel stays rooted at the workspace rather than the durable home.
	[[ "$(unquote "$(environment_value API_SERVER_ENABLED "$block")")" == "true" ]] ||
		fail "core: API_SERVER_ENABLED must be true"
	environment_has_key API_SERVER_KEY "$block" ||
		fail "core: API_SERVER_KEY must be mapped from the private environment"
	environment_has_key OPENCODE_GO_API_KEY "$block" ||
		fail "core: OPENCODE_GO_API_KEY must be mapped from the private environment"
	[[ "$(unquote "$(environment_value SEARXNG_URL "$block")")" == "http://web-search:8080" ]] ||
		fail "core: SEARXNG_URL must point at the private web-search service"
	[[ "$(unquote "$(environment_value FIRECRAWL_API_URL "$block")")" == "http://firecrawl-api:3002" ]] ||
		fail "core: FIRECRAWL_API_URL must point at the private firecrawl-api service, not a hosted vendor"
	# The workspace is always writable; the durable home is a second root so the
	# agent can edit SOUL.md, memories and skills. Hermes keeps its own hard
	# denials for secrets inside those roots.
	[[ "$(unquote "$(environment_value HERMES_WRITE_SAFE_ROOT "$block")")" == "/workspace:/opt/data/SOUL.md:/opt/data/memories:/opt/data/skills" ]] ||
		fail "core: HERMES_WRITE_SAFE_ROOT must be /workspace:/opt/data/SOUL.md:/opt/data/memories:/opt/data/skills"
	[[ "$(unquote "$(environment_value HERMES_DASHBOARD_FILES_ROOT "$block")")" == "/workspace" ]] ||
		fail "core: HERMES_DASHBOARD_FILES_ROOT must be /workspace so the Webapp Files panel cannot browse the durable home"
	for envkey in HERMES_DASHBOARD_BASIC_AUTH_USERNAME \
		HERMES_DASHBOARD_BASIC_AUTH_PASSWORD \
		HERMES_DASHBOARD_BASIC_AUTH_SECRET \
		CLANKA_CORE_WEBAPP_PUBLIC_URL; do
		environment_has_key "$envkey" "$block" ||
			fail "core: $envkey must be mapped so the stock Webapp sign-in and origin stay configured"
	done

	# Sensitive values come from the private Compose .env through interpolation;
	# a literal here would put the secret in the public compose file.
	for envkey in API_SERVER_KEY OPENCODE_GO_API_KEY VOICE_MCP_TOKEN \
		LIGHTS_MCP_TOKEN CLANKA_GITHUB_MCP_TOKEN CLANKA_NTFY_TOKEN \
		HERMES_DASHBOARD_BASIC_AUTH_PASSWORD \
		HERMES_DASHBOARD_BASIC_AUTH_SECRET; do
		value="$(environment_value "$envkey" "$block")"
		if [[ -n "$value" && "$value" != *'${'* ]]; then
			fail "core: $envkey must come from the private Compose environment, not a literal"
		fi
	done
}

# The core networks are private links, not a general bridge. Only the named
# peer services may join each one; core must never join default.
check_core_network_membership() {
	local svc nets net
	while IFS= read -r svc; do
		[[ -n "$svc" ]] || continue
		nets="$(network_names "$(service_block "$svc")")"
		while IFS= read -r net; do
			[[ -n "$net" ]] || continue
			case "$net" in
			core-egress)
				[[ "$svc" == "$CORE_SERVICE" ]] ||
					fail "$svc: core-egress is reserved for the Hermes core"
				;;
			core-search)
				case "$svc" in
				core | web-search) ;;
				*) fail "$svc: core-search is reserved for core and web-search" ;;
				esac
				;;
			core-extract)
				case "$svc" in
				core | firecrawl-api) ;;
				*) fail "$svc: core-extract is reserved for core and firecrawl-api" ;;
				esac
				;;
			core-voice)
				case "$svc" in
				core | voice) ;;
				*) fail "$svc: core-voice is reserved for core and voice" ;;
				esac
				;;
			core-lights)
				case "$svc" in
				core | lights) ;;
				*) fail "$svc: core-lights is reserved for core and lights" ;;
				esac
				;;
			lights-egress)
				[[ "$svc" == lights ]] ||
					fail "$svc: lights-egress is reserved for the lights service"
				;;
			extract-backend)
				case "$svc" in
				firecrawl-*) ;;
				*) fail "$svc: extract-backend is reserved for the Firecrawl stack" ;;
				esac
				;;
			extract-egress)
				case "$svc" in
				firecrawl-api | firecrawl-playwright) ;;
				*) fail "$svc: extract-egress is reserved for firecrawl-api and firecrawl-playwright" ;;
				esac
				;;
			esac
		done <<<"$nets"
	done < <(service_names)
}

network_defined() {
	awk -v name="$1" '
		/^networks:[[:space:]]*(#.*)?$/ { in_networks=1; next }
		in_networks && /^[^[:space:]#]/ { exit 1 }
		in_networks && $0 ~ "^  " name ":[[:space:]]*(#.*)?$" { found=1; exit 0 }
		END { exit(found ? 0 : 1) }
	' "$COMPOSE_FILE"
}

network_definition() {
	local name=$1
	awk -v name="$name" '
		/^networks:[[:space:]]*(#.*)?$/ { in_networks=1; next }
		in_networks && /^[^[:space:]#]/ { in_networks=0; inside=0 }
		in_networks && $0 ~ "^  " name ":[[:space:]]*(#.*)?$" { inside=1; next }
		inside && /^  [A-Za-z0-9_.-]+:/ { inside=0 }
		inside { print }
	' "$COMPOSE_FILE"
}

# The four sibling links are internal; only core-egress may leave the host.
# Reject external/name overrides so a core network cannot be silently redirected.
check_core_network_definitions() {
	local name block
	[[ -n "$(service_block "$CORE_SERVICE")" ]] || return
	for name in core-search core-extract core-voice core-lights; do
		block="$(network_definition "$name")"
		if ! network_defined "$name"; then
			fail "$name: network definition is required for the private core link"
		elif ! grep -qE '^    internal:[[:space:]]*true' <<<"$block"; then
			fail "$name: must be internal: true; it is a private service link"
		fi
		if grep -qE '^    (external|name):' <<<"$block"; then
			fail "$name: external or custom network overrides are not allowed"
		fi
	done
	block="$(network_definition core-egress)"
	if ! network_defined core-egress; then
		fail "core-egress: network definition is required for approved upstream traffic"
	elif grep -qE '^    internal:[[:space:]]*true' <<<"$block"; then
		fail "core-egress: must not be internal; it carries approved upstream traffic"
	fi
	if grep -qE '^    (external|name):' <<<"$block"; then
		fail "core-egress: external or custom network overrides are not allowed"
	fi
	if grep -qw lights-egress <<<"$(network_names "$(service_block lights)")"; then
		block="$(network_definition lights-egress)"
		if ! network_defined lights-egress; then
			fail "lights-egress: network definition is required for the OpenRGB SDK path"
		elif grep -qE '^    internal:[[:space:]]*true' <<<"$block"; then
			fail "lights-egress: must not be internal; it carries the OpenRGB SDK connection"
		fi
		if grep -qE '^    (external|name):' <<<"$block"; then
			fail "lights-egress: external or custom network overrides are not allowed"
		fi
	fi
}

volume_header_value() {
	local name=$1
	awk -v name="$name" '
		/^volumes:[[:space:]]*(#.*)?$/ { in_volumes=1; next }
		in_volumes && /^[^[:space:]#]/ { in_volumes=0 }
		in_volumes && $0 ~ "^  " name ":" {
			sub("^  " name ":[[:space:]]*", "")
			sub(/[[:space:]]*#.*$/, "")
			sub(/[[:space:]]+$/, "")
			print
			exit
		}
	' "$COMPOSE_FILE"
}

volume_definition() {
	local name=$1
	awk -v name="$name" '
		/^volumes:[[:space:]]*(#.*)?$/ { in_volumes=1; next }
		in_volumes && /^[^[:space:]#]/ { in_volumes=0; inside=0 }
		in_volumes && $0 ~ "^  " name ":" { inside=1; next }
		inside && /^  [A-Za-z0-9_.-]+:/ { inside=0 }
		inside { print }
	' "$COMPOSE_FILE"
}

# Named core volumes must stay plain Docker-managed volumes; driver_opts,
# external, name aliases or inline mappings could turn them into hidden host
# bind mounts or point them at legacy data.
check_core_volume_definitions() {
	local name inline block
	[[ -n "$(service_block "$CORE_SERVICE")" ]] || return
	for name in hermes-home hermes-workspace; do
		inline="$(volume_header_value "$name")"
		if [[ -n "$inline" ]]; then
			fail "$name: core named volume must not set inline options (driver, driver_opts, external or name)"
		fi
		block="$(volume_definition "$name")"
		if grep -qE '^    [A-Za-z0-9_."'\''-]+:' < <(grep -vE '^[[:space:]]*(#.*)?$' <<<"$block"); then
			fail "$name: core named volume must not set driver, driver_opts, external or name"
		fi
	done
}

# Keep each credential with the service that owns it. CORE_ONLY_ENV and the
# SHARED_ENV_RESERVATIONS pairs are checked as key names only; the values are
# never read.
check_credential_boundaries() {
	local svc block key allowed pair
	while IFS= read -r svc; do
		[[ -n "$svc" ]] || continue
		block="$(service_block "$svc")"
		for key in $CORE_ONLY_ENV; do
			if environment_has_key "$key" "$block" && [[ "$svc" != "$CORE_SERVICE" ]]; then
				fail "$svc: $key is reserved for the Hermes core"
			fi
		done
		for pair in $SHARED_ENV_RESERVATIONS; do
			key="${pair%%:*}"
			allowed="${pair#*:}"
			if environment_has_key "$key" "$block"; then
				case ",$allowed," in
				*",$svc,"*) ;;
				*) fail "$svc: $key is reserved for ${allowed//,/ and }" ;;
				esac
			fi
		done
	done < <(service_names)

	# The receiver key is a host-private file, never a core or model mount.
	while IFS= read -r svc; do
		[[ -n "$svc" ]] || continue
		block="$(service_block "$svc")"
		if grep -qF -- '/run/secrets/soloist' <<<"$block" ||
			grep -qF -- 'soloist}/api-key' <<<"$block"; then
			[[ "$svc" == "soloist" ]] ||
				fail "$svc: the Soloist receiver key is private to soloist"
		fi
	done < <(service_names)
}

# The voice bridge stays on internal-only networks (voice-models, core-voice)
# with zero host port publications. Docker cannot publish ports when all
# attached networks are internal, and publishing /mcp (:8788) would widen
# speaker control. The /busy probe must stay explicitly bound to container
# loopback (127.0.0.1:<port>) so deploy-watch can query it via `docker exec`.
check_voice_publications() {
	local block busy_addr
	block="$(service_block "$VOICE_SERVICE")"
	[[ -n "$block" ]] || return

	if [[ "$(key_count ports "$block")" -ne 0 ]]; then
		fail "voice: must not publish host ports (both voice networks are internal: true, and /mcp :$VOICE_MCP_PORT must stay private)"
	fi
	if ! environment_has_key VOICE_BUSY_ADDR "$block"; then
		fail "voice: VOICE_BUSY_ADDR must be configured to 127.0.0.1:<port> so deploy-watch can defer maintenance"
		return
	fi
	busy_addr="$(unquote "$(environment_value VOICE_BUSY_ADDR "$block")")"
	if [[ "$busy_addr" != 127.0.0.1:* ]]; then
		fail "voice: VOICE_BUSY_ADDR must bind container loopback 127.0.0.1:<port>, found '${busy_addr:-<non-block-or-empty>}'"
	fi
}

main() {
	[[ -f "$COMPOSE_FILE" ]] || {
		fail "missing compose file $COMPOSE_FILE"
		exit 1
	}
	local services svc
	services="$(service_names)"
	if [[ -z "$services" ]]; then
		fail "no services found in $COMPOSE_FILE"
	else
		while IFS= read -r svc; do
			[[ -n "$svc" ]] && check_service "$svc"
		done <<<"$services"
	fi
	check_no_compose_inheritance
	check_dbus_mounts
	check_core_isolation
	check_firecrawl_isolation
	check_core_network_membership
	check_core_network_definitions
	check_core_volume_definitions
	check_credential_boundaries
	check_voice_publications

	if ((FAILURES > 0)); then
		printf 'check: %d failure(s), %d warning(s)\n' "$FAILURES" "$WARNINGS" >&2
		exit 1
	fi
	printf 'check: OK (%d service(s), %d warning(s))\n' \
		"$(wc -w <<<"$services" | tr -d ' ')" "$WARNINGS"
}

main "$@"
