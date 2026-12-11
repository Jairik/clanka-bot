#!/bin/sh
# First-boot seeding and hand-off for the persistent Hermes core.
#
# Runs as the image's unprivileged hermes user (uid/gid 10000) with
# cap_drop: ALL, so it cannot chown the home or start the s6 supervision tree.
# It uses the image's own non-PID-1 path instead: stage2-hook migrates and
# seeds a fresh HERMES_HOME, then main-wrapper starts one foreground gateway.
set -eu

hermes_home="${HERMES_HOME:-/opt/data}"
env_file="$hermes_home/.env"
config_file="$hermes_home/config.yaml"

umask 077
mkdir -p "$hermes_home/skills"

# Seed missing files before applying the optional speaker registration.
if [ ! -f "$config_file" ]; then
	cp /opt/clanka/config.yaml "$config_file"
	chmod 0600 "$config_file"
fi

# Hermes loads $HERMES_HOME/.env with override=True. Materialize the Compose
# credentials and the explicit integration opt-ins into it so the file stays
# the single source of truth and stage2 does not warn about (or silently
# prefer) a duplicate environment value. An empty Compose value leaves any
# durable file value alone; stage2 generates an API key on a fresh home when
# none is provided. Provisioning also seeds the pinned Spotify plugin when
# CLANKA_SPOTIFY_ENABLED is set.
/opt/hermes/.venv/bin/python /opt/clanka/provision.py "$env_file" "$config_file"
unset API_SERVER_KEY OPENCODE_GO_API_KEY VOICE_MCP_TOKEN LIGHTS_MCP_TOKEN \
	CLANKA_GITHUB_MCP_ENABLED CLANKA_GITHUB_MCP_TOKEN CLANKA_LIGHTS_ENABLED \
	CLANKA_SPOTIFY_ENABLED CLANKA_SPOTIFY_CLIENT_ID CLANKA_SPOTIFY_REDIRECT_URI CLANKA_SPOTIFY_DEVICE_NAME \
	CLANKA_NTFY_ENABLED CLANKA_NTFY_TOPIC CLANKA_NTFY_SERVER_URL \
	CLANKA_NTFY_TOKEN CLANKA_NTFY_PUBLISH_TOPIC CLANKA_NTFY_ALLOWED_USERS \
	CLANKA_NTFY_HOME_CHANNEL CLANKA_NTFY_MARKDOWN \
	CLANKA_CORE_WEBAPP_PUBLIC_URL 2>/dev/null || true

# Keep existing personality and skills after the first boot.
if [ ! -f "$hermes_home/SOUL.md" ]; then
	cp /opt/clanka/SOUL.md "$hermes_home/SOUL.md"
fi
for source in /opt/clanka/skills/*; do
	[ -d "$source" ] || continue
	name="$(basename "$source")"
	[ -e "$hermes_home/skills/$name" ] || cp -R "$source" "$hermes_home/skills/$name"
done

# Same order as the image's documented `--init` fallback: bootstrap, then run
# the requested command (CMD is `gateway run --no-supervise`).
sh /opt/hermes/docker/stage2-hook.sh
exec /opt/hermes/docker/main-wrapper.sh "$@"
