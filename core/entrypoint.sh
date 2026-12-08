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

umask 077
mkdir -p "$hermes_home/skills"

# Hermes loads $HERMES_HOME/.env with override=True. Materialize the two
# credentials Compose passes so the file stays the single source of truth and
# stage2 does not warn about (or silently prefer) a duplicate environment
# value. An empty Compose value leaves any durable file value alone; stage2
# generates an API key on a fresh home when none is provided.
/opt/hermes/.venv/bin/python - "$env_file" <<'PY'
# Use the same dotenv parser as Hermes and preserve other settings in the file.
import os
import sys

from dotenv import set_key

path = sys.argv[1]
for name in ("API_SERVER_KEY", "OPENCODE_GO_API_KEY"):
    value = os.environ.get(name)
    if value:
        set_key(path, name, value)
PY
unset API_SERVER_KEY OPENCODE_GO_API_KEY 2>/dev/null || true

# Seed only a fresh home. A durable volume is the operator's: never overwrite
# config.yaml, SOUL.md or a skill that already exists after the first boot.
if [ ! -f "$hermes_home/config.yaml" ]; then
	cp /opt/clanka/config.yaml "$hermes_home/config.yaml"
	chmod 0600 "$hermes_home/config.yaml"
fi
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
