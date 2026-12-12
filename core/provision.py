#!/usr/bin/env python3
"""Apply the explicit Compose opt-ins to a durable Hermes home.

The entrypoint calls this once per boot, before the gateway starts. It is the
one place that turns a private environment value into a durable Hermes
setting, so first boot and later upgrades agree and operator edits survive.

Monster opts in through both credentials in the private Hermes profile only.
For Compose integrations, a real integration is registered only when its own
``CLANKA_<NAME>_ENABLED`` switch is truthy. The legacy names the old assistant
used (``GITHUB_TOKEN``, ``SPOTIFY_CLIENT_ID``, ``NTFY_TOPIC``) are never read
here: Compose does not pass them to the core container, and a topic or token
left in the shared .env cannot make Hermes contact a real recipient.

Secrets are written to ``$HERMES_HOME/.env`` and referenced from
``config.yaml`` as ``${NAME}``. This file never receives a literal secret.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from dotenv import dotenv_values
from ruamel.yaml import YAML

TRUTHY = {"1", "true", "yes", "on"}

# The minimum read surface: identity, repository content and search, issues and
# pull requests. Write tools are filtered twice: the hosted server runs the
# /readonly endpoint with X-MCP-Readonly, and Hermes only registers these
# names. Keep this list in sync with docs/deploy.md.
GITHUB_TOOLS = (
    "get_me",
    "get_file_contents",
    "search_repositories",
    "search_code",
    "search_issues",
    "list_issues",
    "issue_read",
    "list_pull_requests",
    "pull_request_read",
)

# The only lights tools Hermes sees: listing the saved controllers and one
# write. Scanning is deliberately absent so a model cannot enumerate nearby
# Bluetooth devices.
LIGHTS_TOOLS = ("lights_list", "lights_set")

DEFAULT_GITHUB_URL = "https://api.githubcopilot.com/mcp/readonly"
DEFAULT_LIGHTS_URL = "http://lights:8790/mcp"


def enabled(env: dict[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in TRUTHY


def clean(env: dict[str, str], name: str) -> str:
    return env.get(name, "").strip()


def literal_dollars(value: str) -> str:
    """Escape literal ``${`` sequences for the pinned python-dotenv parser.

    python-dotenv expands ``${NAME}`` in single- and double-quoted values
    alike, so quoting alone cannot preserve a credential that contains one.
    The pinned parser accepts an empty variable name and a ``:-`` default, so
    ``${:-$}`` resolves to a literal ``$`` before the brace and
    ``${:-$}{FOO}`` round-trips to ``${FOO}``. A bare ``$BAR`` is not a
    variable reference in that grammar and is left untouched.
    """
    return value.replace("${", "${:-$}{")


def set_env(path: Path, name: str, value: str) -> None:
    """Upsert one KEY=value line, preserving comments and other settings.

    Mirrors python-dotenv's set_key quoting for the characters a token can
    carry, plus the literal-``$`` escape above so Hermes's dotenv loader reads
    the credential back byte-identically. Values here are single-line.
    """
    if "\n" in value or "\r" in value:
        raise ValueError(f"{name} must be a single line")
    encoded = literal_dollars(value)
    rendered = encoded
    if any(ch in encoded for ch in ' \t#"\'') or encoded == "":
        escaped = encoded.replace("\\", "\\\\").replace('"', '\\"')
        rendered = f'"{escaped}"'
    line = f"{name}={rendered}"
    existing = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    replaced = False
    output: list[str] = []
    for current in existing:
        key = current.split("=", 1)[0].strip()
        if not current.lstrip().startswith("#") and key == name:
            if not replaced:
                output.append(line)
                replaced = True
            continue
        output.append(current)
    if not replaced:
        output.append(line)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as draft:
        try:
            draft.write("\n".join(output) + "\n")
            draft.flush()
            os.replace(draft.name, path)
        finally:
            Path(draft.name).unlink(missing_ok=True)


def write_config(path: Path, config: dict) -> None:
    yaml = YAML()
    with NamedTemporaryFile("w", dir=path.parent, delete=False) as draft:
        try:
            yaml.dump(config, draft)
            draft.flush()
            os.replace(draft.name, path)
        finally:
            Path(draft.name).unlink(missing_ok=True)
    path.chmod(0o600)


def add_server(config: dict, name: str, server: dict) -> bool:
    servers = config.setdefault("mcp_servers", {})
    if servers is None:
        config["mcp_servers"] = servers = {}
    if name in servers:
        return False
    servers[name] = server
    return True


def enable_plugin(name: str, config: dict, source: Path, home: Path) -> bool:
    """Seed a bundled plugin for stock Webapp and voice API sessions."""
    plugins = config.get("plugins")
    if plugins is None:
        config["plugins"] = plugins = {}
    if not isinstance(plugins, dict):
        raise ValueError("plugins must be a mapping")
    disabled = plugins.get("disabled")
    if isinstance(disabled, list) and name in disabled:
        # An explicit operator disable wins over the integration switch.
        return False
    enabled = plugins.get("enabled")
    if enabled is None:
        plugins["enabled"] = enabled = []
    if not isinstance(enabled, list):
        raise ValueError("plugins.enabled must be a list")
    changed = False
    if name not in enabled:
        enabled.append(name)
        changed = True

    destination = home / "plugins" / name
    if not destination.exists():
        shutil.copytree(source / "plugins" / name, destination)

    toolset = config.get("platform_toolsets")
    if toolset is None:
        config["platform_toolsets"] = toolset = {}
    if not isinstance(toolset, dict):
        raise ValueError("platform_toolsets must be a mapping")
    for platform, default in (("cli", "hermes-cli"), ("api_server", "hermes-api-server")):
        current = toolset.get(platform)
        if current is None:
            current = [default]
        elif isinstance(current, str):
            current = [current]
        if not isinstance(current, list):
            raise ValueError(f"platform_toolsets.{platform} must be a list")
        if name not in current:
            toolset[platform] = [*current, name]
            changed = True
    return changed


def provision(home: Path, source: Path, env: dict[str, str]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    env_file = home / ".env"
    config_file = home / "config.yaml"
    yaml = YAML()

    for name in ("API_SERVER_KEY", "OPENCODE_GO_API_KEY", "VOICE_MCP_TOKEN"):
        value = clean(env, name)
        if value:
            set_env(env_file, name, value)

    config = yaml.load(config_file) if config_file.exists() else {}
    if config is None:
        config = {}
    changed = False

    # Speaker MCP (T-02): registered with the shared voice bearer.
    voice_token = clean(env, "VOICE_MCP_TOKEN")
    if voice_token:
        speaker = yaml.load((source / "speaker-mcp.yaml").read_text(encoding="utf-8"))
        changed |= add_server(config, "voice", speaker)
        display = config.get("display")
        if display is None:
            config["display"] = display = {}
        if "busy_input_mode" not in display:
            display["busy_input_mode"] = "queue"
            changed = True

    # GitHub (T-04): GitHub's hosted read-only endpoint, authenticated with a
    # fine-grained read token. The token stays in the durable .env; config only
    # carries the ${...} reference.
    github_token = clean(env, "CLANKA_GITHUB_MCP_TOKEN")
    if enabled(env, "CLANKA_GITHUB_MCP_ENABLED") and github_token:
        set_env(env_file, "GITHUB_MCP_TOKEN", github_token)
        tools = list(GITHUB_TOOLS)
        changed |= add_server(
            config,
            "github",
            {
                "url": DEFAULT_GITHUB_URL,
                "headers": {
                    "Authorization": "Bearer ${GITHUB_MCP_TOKEN}",
                    "X-MCP-Tools": ",".join(tools),
                    "X-MCP-Readonly": "true",
                },
                "timeout": 60,
                "tools": {"include": tools, "prompts": False, "resources": False},
            },
        )

    # Lights (T-04): one resident Bleak service on the private core-lights
    # network. The bearer is service-local; a short or missing token leaves the
    # server unregistered rather than exposing an open endpoint.
    lights_token = clean(env, "LIGHTS_MCP_TOKEN")
    if enabled(env, "CLANKA_LIGHTS_ENABLED") and len(lights_token) >= 16:
        set_env(env_file, "LIGHTS_MCP_TOKEN", lights_token)
        changed |= add_server(
            config,
            "lights",
            {
                "url": DEFAULT_LIGHTS_URL,
                "headers": {"Authorization": "Bearer ${LIGHTS_MCP_TOKEN}"},
                "timeout": 30,
                "tools": {
                    "include": list(LIGHTS_TOOLS),
                    "prompts": False,
                    "resources": False,
                },
            },
        )

    # Only the durable container profile opts in, never the legacy Compose env.
    profile = dotenv_values(env_file, interpolate=False) if env_file.exists() else {}
    if (profile.get("MONSTER_EMAIL") or "").strip() and profile.get("MONSTER_PASSWORD"):
        changed |= enable_plugin("monster", config, source, home)

    # Spotify (T-04): the official plugin at the pinned catalog revision. The
    # plugin owns its own PKCE tokens in auth.json; the receiver keeps its
    # separate Soloist key and data directory.
    if enabled(env, "CLANKA_SPOTIFY_ENABLED"):
        client_id = clean(env, "CLANKA_SPOTIFY_CLIENT_ID")
        redirect = clean(env, "CLANKA_SPOTIFY_REDIRECT_URI")
        if client_id:
            set_env(env_file, "HERMES_SPOTIFY_CLIENT_ID", client_id)
        if redirect:
            set_env(env_file, "HERMES_SPOTIFY_REDIRECT_URI", redirect)
        changed |= enable_plugin("spotify", config, source, home)
        device_name = clean(env, "CLANKA_SPOTIFY_DEVICE_NAME")
        if device_name:
            spotify = config.get("spotify")
            if spotify is None:
                config["spotify"] = spotify = {}
            if isinstance(spotify, dict) and "default_device_name" not in spotify:
                spotify["default_device_name"] = device_name
                changed = True

    # ntfy (T-04): native platform, outbound-capable only after the owner opts
    # in. A topic is mandatory and must look like a topic, so an empty or
    # default value can never publish to a real recipient.
    ntfy_topic = clean(env, "CLANKA_NTFY_TOPIC")
    if enabled(env, "CLANKA_NTFY_ENABLED") and ntfy_topic:
        if any(
            ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
            for ch in ntfy_topic
        ):
            raise ValueError("CLANKA_NTFY_TOPIC must be an ntfy topic name")
        platforms = config.get("platforms")
        if platforms is None:
            config["platforms"] = platforms = {}
        if not isinstance(platforms, dict):
            raise ValueError("platforms must be a mapping")
        existing = platforms.get("ntfy")
        active = existing is None or (
            isinstance(existing, dict) and existing.get("enabled", True) is not False
        )
        if existing is None:
            platforms["ntfy"] = {"enabled": True}
            changed = True
        if active:
            # Hermes reads these native settings at startup and when cron delivers.
            for key in (
                "NTFY_TOPIC", "NTFY_PUBLISH_TOPIC", "NTFY_ALLOWED_USERS",
                "NTFY_HOME_CHANNEL", "NTFY_SERVER_URL", "NTFY_TOKEN", "NTFY_MARKDOWN",
            ):
                value = clean(env, f"CLANKA_{key}")
                if value:
                    set_env(env_file, key, value)

    # Webapp origin (T-03) is applied only when the operator sets it.
    public_url = clean(env, "CLANKA_CORE_WEBAPP_PUBLIC_URL")
    if public_url:
        webapp = config.get("webapp")
        if webapp is None:
            config["webapp"] = webapp = yaml.load(
                (source / "config.yaml").read_text(encoding="utf-8")
            )["webapp"]
        if isinstance(webapp, dict) and webapp.get("public_url") != public_url:
            webapp["public_url"] = public_url
            changed = True

    if changed:
        write_config(config_file, config)


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: provision.py ENV_FILE CONFIG_FILE", file=sys.stderr)
        return 2
    home = Path(argv[2]).parent
    source = Path(os.environ.get("CLANKA_CORE_SOURCE", "/opt/clanka"))
    try:
        provision(home, source, dict(os.environ))
    except (OSError, ValueError) as exc:
        print(f"provision: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
