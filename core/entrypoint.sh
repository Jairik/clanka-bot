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
# credentials so the file stays the single source of truth and
# stage2 does not warn about (or silently prefer) a duplicate environment
# value. An empty Compose value leaves any durable file value alone; stage2
# generates an API key on a fresh home when none is provided.
/opt/hermes/.venv/bin/python - "$env_file" "$config_file" <<'PY'
# Use the same dotenv parser as Hermes and preserve other settings in the file.
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from dotenv import set_key
from ruamel.yaml import YAML

path = sys.argv[1]
for name in ("API_SERVER_KEY", "OPENCODE_GO_API_KEY", "VOICE_MCP_TOKEN"):
    value = os.environ.get(name)
    if value:
        set_key(path, name, value)

# Apply the Compose settings in one atomic update to the existing home.
speaker_token = os.environ.get("VOICE_MCP_TOKEN")
public_url = os.environ.get("CLANKA_CORE_WEBAPP_PUBLIC_URL", "").strip()
if speaker_token or public_url:
    config_path = Path(sys.argv[2])
    yaml = YAML()
    config = yaml.load(config_path) or {}
    changed = False
    if speaker_token:
        if config.get("mcp_servers") is None:
            config["mcp_servers"] = {}
        servers = config["mcp_servers"]
        if config.get("display") is None:
            config["display"] = {}
        display = config["display"]
        if "voice" not in servers:
            servers["voice"] = yaml.load(Path("/opt/clanka/speaker-mcp.yaml"))
            changed = True
        if "busy_input_mode" not in display:
            display["busy_input_mode"] = "queue"
            changed = True
    if public_url:
        # The Webapp validates the origin and keeps its listener off if invalid.
        if config.get("webapp") is None:
            config["webapp"] = yaml.load(Path("/opt/clanka/config.yaml"))["webapp"]
        webapp = config["webapp"]
        if isinstance(webapp, dict) and webapp.get("public_url") != public_url:
            webapp["public_url"] = public_url
            changed = True
    if changed:
        with NamedTemporaryFile("w", dir=config_path.parent, delete=False) as draft:
            try:
                yaml.dump(config, draft)
                draft.flush()
                os.replace(draft.name, config_path)
            finally:
                Path(draft.name).unlink(missing_ok=True)
PY
unset API_SERVER_KEY OPENCODE_GO_API_KEY VOICE_MCP_TOKEN CLANKA_CORE_WEBAPP_PUBLIC_URL 2>/dev/null || true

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
