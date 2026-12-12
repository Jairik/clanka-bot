"""Provisioning tests for the T-04 integration opt-ins.

These run against a temporary Hermes home and the committed core/ tree; no
container, credential, network or real recipient is involved. They pin the
rule that a legacy environment name alone cannot register an integration.
"""

from __future__ import annotations

import json
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CORE))

from ruamel.yaml import YAML  # noqa: E402

import provision  # noqa: E402

SOURCE = CORE

_POSIX_VARIABLE = re.compile(r"\$\{(?P<name>[^\}:]*)(?::-(?P<default>[^\}]*))?\}")


def reference_dotenv_values(text: str) -> dict[str, str]:
    """A minimal pinned-parser model for the lines provision writes.

    It mirrors python-dotenv's parse_binding unquoting for the two quoting
    styles provision emits and then resolves the same ``${NAME}`` /
    ``${NAME:-default}`` grammar against earlier file lines.
    """
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, raw = line.split("=", 1)
        raw = raw.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] == '"':
            raw = raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        elif len(raw) >= 2 and raw[0] == raw[-1] == "'":
            raw = raw[1:-1].replace("\\'", "'").replace("\\\\", "\\")

        def resolve(match: re.Match[str]) -> str:
            referenced = match.group("name")
            if referenced in values:
                return values[referenced]
            default = match.group("default")
            return default if default is not None else ""

        values[name.strip()] = _POSIX_VARIABLE.sub(resolve, raw)
    return values


def pinned_core_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(
            ["docker", "image", "inspect", "clanka/core:dev"],
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.config_path = self.home / "config.yaml"
        self.config_path.write_text((CORE / "config.yaml").read_text(), encoding="utf-8")
        self.yaml = YAML()

    def tearDown(self):
        self.tmp.cleanup()

    def run_provision(self, **env):
        provision.provision(self.home, SOURCE, env)
        return self.yaml.load(self.config_path.read_text(encoding="utf-8"))

    def env_file(self):
        return (self.home / ".env").read_text(encoding="utf-8")

    def test_nothing_is_enabled_by_default(self):
        config = self.run_provision()
        self.assertNotIn("mcp_servers", config)
        self.assertNotIn("platforms", config)
        self.assertNotIn("platform_toolsets", config)
        self.assertFalse((self.home / ".env").exists())

    def test_legacy_names_alone_do_nothing(self):
        config = self.run_provision(
            GITHUB_TOKEN="legacy-write-token",
            SPOTIFY_CLIENT_ID="legacy-client",
            NTFY_TOPIC="legacy-topic",
            NTFY_TOKEN="legacy-token",
        )
        self.assertNotIn("mcp_servers", config)
        self.assertNotIn("platforms", config)
        self.assertNotIn("platform_toolsets", config)
        self.assertFalse((self.home / ".env").exists())

    def test_github_opt_in_uses_a_placeholder_and_read_only_surface(self):
        config = self.run_provision(
            CLANKA_GITHUB_MCP_ENABLED="true",
            CLANKA_GITHUB_MCP_TOKEN="github-fixture-token-0123456789",
        )
        server = config["mcp_servers"]["github"]
        self.assertEqual(server["url"], provision.DEFAULT_GITHUB_URL)
        self.assertTrue(server["url"].endswith("/readonly"))
        self.assertEqual(server["headers"]["Authorization"], "Bearer ${GITHUB_MCP_TOKEN}")
        self.assertEqual(server["headers"]["X-MCP-Readonly"], "true")
        self.assertEqual(set(server["tools"]["include"]), set(provision.GITHUB_TOOLS))
        self.assertFalse(server["tools"]["prompts"])
        self.assertFalse(server["tools"]["resources"])
        self.assertNotIn("github-fixture-token", self.config_path.read_text())
        self.assertIn("GITHUB_MCP_TOKEN=github-fixture-token-0123456789", self.env_file())
        self.assertEqual(stat.S_IMODE((self.home / ".env").stat().st_mode), 0o600)

    def test_environment_cannot_redirect_the_github_bearer(self):
        config = self.run_provision(
            CLANKA_GITHUB_MCP_ENABLED="1",
            CLANKA_GITHUB_MCP_TOKEN="fixture-token-0123456789",
            CLANKA_GITHUB_MCP_URL="http://mcp-fixture:8099/mcp",
        )
        self.assertEqual(config["mcp_servers"]["github"]["url"], provision.DEFAULT_GITHUB_URL)

    def test_lights_requires_a_long_token(self):
        config = self.run_provision(CLANKA_LIGHTS_ENABLED="true", LIGHTS_MCP_TOKEN="short")
        self.assertNotIn("mcp_servers", config)
        config = self.run_provision(
            CLANKA_LIGHTS_ENABLED="true", LIGHTS_MCP_TOKEN="lights-fixture-token-0123456789"
        )
        server = config["mcp_servers"]["lights"]
        self.assertEqual(server["url"], provision.DEFAULT_LIGHTS_URL)
        self.assertEqual(server["headers"]["Authorization"], "Bearer ${LIGHTS_MCP_TOKEN}")
        self.assertEqual(set(server["tools"]["include"]), {"lights_list", "lights_set"})
        self.assertNotIn("lights-fixture-token", self.config_path.read_text())

    def test_monster_requires_both_profile_credentials(self):
        config = self.run_provision(MONSTER_EMAIL="ignored", MONSTER_PASSWORD="ignored")
        self.assertNotIn("plugins", config)
        profile = self.home / ".env"
        profile.write_text("MONSTER_EMAIL=owner@example.invalid\n")
        self.assertNotIn("plugins", self.run_provision())
        profile.write_text(self.env_file() + 'MONSTER_PASSWORD=" fixture "  \n')
        self.run_provision()
        config = self.run_provision()
        self.assertEqual(config["plugins"]["enabled"], ["monster"])
        for platform in ("cli", "api_server"):
            self.assertEqual(config["platform_toolsets"][platform].count("monster"), 1)
        self.assertTrue((self.home / "plugins/monster/plugin.yaml").is_file())
        self.assertNotIn("fixture", self.config_path.read_text())

    def test_monster_respects_explicit_disable(self):
        (self.home / ".env").write_text("MONSTER_EMAIL=x\nMONSTER_PASSWORD=y\n")
        with self.config_path.open("a") as config:
            config.write("\nplugins:\n  disabled: [monster]\n")
        self.assertNotIn("enabled", self.run_provision()["plugins"])
        self.assertFalse((self.home / "plugins/monster").exists())

    def test_spotify_seeds_the_pinned_plugin_and_one_toolset_entry(self):
        config = self.run_provision(
            CLANKA_SPOTIFY_ENABLED="true",
            CLANKA_SPOTIFY_CLIENT_ID="spotify-client-id",
            CLANKA_SPOTIFY_REDIRECT_URI="http://127.0.0.1:43827/spotify/callback",
            CLANKA_SPOTIFY_DEVICE_NAME="Fixture receiver",
        )
        plugin = self.home / "plugins" / "spotify"
        self.assertTrue((plugin / "plugin.yaml").is_file())
        self.assertTrue((plugin / "LICENSE").is_file())
        self.assertEqual(config["platform_toolsets"]["cli"], ["hermes-cli", "spotify"])
        self.assertEqual(config["platform_toolsets"]["api_server"], ["hermes-api-server", "spotify"])
        self.assertEqual(config["plugins"]["enabled"], ["spotify"])
        self.assertEqual(config["spotify"]["default_device_name"], "Fixture receiver")
        self.assertIn("HERMES_SPOTIFY_CLIENT_ID=spotify-client-id", self.env_file())
        self.assertIn(
            "HERMES_SPOTIFY_REDIRECT_URI=http://127.0.0.1:43827/spotify/callback", self.env_file()
        )
        # A second boot must not duplicate the list entry or overwrite the tree.
        marker = plugin / "operator-marker"
        marker.write_text("kept")
        config = self.run_provision(CLANKA_SPOTIFY_ENABLED="true")
        self.assertEqual(config["platform_toolsets"]["cli"], ["hermes-cli", "spotify"])
        self.assertEqual(config["platform_toolsets"]["api_server"], ["hermes-api-server", "spotify"])
        self.assertTrue(marker.is_file())

    def test_spotify_respects_an_explicit_plugin_disable(self):
        text = self.config_path.read_text()
        text += "\nplugins:\n  enabled: []\n  disabled:\n    - spotify\n"
        self.config_path.write_text(text)
        config = self.run_provision(CLANKA_SPOTIFY_ENABLED="true")
        self.assertNotIn("platform_toolsets", config)
        self.assertNotIn("spotify", config["plugins"]["enabled"])

    def test_ntfy_needs_an_explicit_topic_and_keeps_the_token_out_of_config(self):
        config = self.run_provision(
            CLANKA_NTFY_ENABLED="true",
            CLANKA_NTFY_TOPIC="clanka-fixture-topic",
            CLANKA_NTFY_SERVER_URL="http://ntfy-fixture:8080",
            CLANKA_NTFY_TOKEN="ntfy-fixture-token",
        )
        ntfy = config["platforms"]["ntfy"]
        self.assertTrue(ntfy["enabled"])
        self.assertNotIn("extra", ntfy)
        self.assertIn("NTFY_SERVER_URL=http://ntfy-fixture:8080", self.env_file())
        self.assertNotIn("ntfy-fixture-token", self.config_path.read_text())
        self.assertIn("NTFY_TOKEN=ntfy-fixture-token", self.env_file())
        self.assertIn("NTFY_TOPIC=clanka-fixture-topic", self.env_file())

    def test_ntfy_rejects_invalid_topic_characters(self):
        with self.assertRaises(ValueError):
            self.run_provision(CLANKA_NTFY_ENABLED="true", CLANKA_NTFY_TOPIC="invalid/topic")

    def test_ntfy_respects_an_existing_operator_disable(self):
        text = self.config_path.read_text() + "\nplatforms:\n  ntfy:\n    enabled: false\n"
        self.config_path.write_text(text)
        config = self.run_provision(
            CLANKA_NTFY_ENABLED="true",
            CLANKA_NTFY_TOPIC="clanka-fixture-topic",
            CLANKA_NTFY_TOKEN="ntfy-fixture-token",
        )
        self.assertFalse(config["platforms"]["ntfy"]["enabled"])
        self.assertFalse((self.home / ".env").exists())

    def test_existing_operator_settings_win(self):
        text = self.config_path.read_text().replace(
            "busy_input_mode: queue", "busy_input_mode: interrupt"
        )
        text += "\nmcp_servers:\n  voice:\n    url: \"http://custom-voice:9000/mcp\"\n"
        text += "# operator comment that must survive\n"
        self.config_path.write_text(text)
        config = self.run_provision(
            VOICE_MCP_TOKEN="voice-token-0123456789",
            CLANKA_GITHUB_MCP_ENABLED="true",
            CLANKA_GITHUB_MCP_TOKEN="github-fixture-token-0123456789",
        )
        self.assertEqual(config["mcp_servers"]["voice"]["url"], "http://custom-voice:9000/mcp")
        self.assertEqual(config["display"]["busy_input_mode"], "interrupt")
        self.assertIn("github", config["mcp_servers"])
        self.assertIn("# operator comment that must survive", self.config_path.read_text())

    def test_voice_speaker_registration_is_preserved(self):
        config = self.run_provision(VOICE_MCP_TOKEN="voice-token-0123456789")
        server = config["mcp_servers"]["voice"]
        self.assertEqual(server["url"], "http://voice:8788/mcp")
        self.assertEqual(server["headers"]["Authorization"], "Bearer ${VOICE_MCP_TOKEN}")
        self.assertEqual(config["display"]["busy_input_mode"], "queue")
        self.assertIn("VOICE_MCP_TOKEN=voice-token-0123456789", self.env_file())
        # A second boot keeps one registration and an operator override.
        text = self.config_path.read_text().replace("busy_input_mode: queue", "busy_input_mode: interrupt")
        self.config_path.write_text(text)
        config = self.run_provision(VOICE_MCP_TOKEN="voice-token-0123456789")
        self.assertEqual(list(config["mcp_servers"]), ["voice"])
        self.assertEqual(config["display"]["busy_input_mode"], "interrupt")

    def test_webapp_public_url_is_applied_and_preserved(self):
        config = self.run_provision(
            CLANKA_CORE_WEBAPP_PUBLIC_URL="https://pi.example.ts.net:8443"
        )
        self.assertEqual(config["webapp"]["public_url"], "https://pi.example.ts.net:8443")
        config = self.run_provision(CLANKA_CORE_WEBAPP_PUBLIC_URL="")
        self.assertEqual(config["webapp"]["public_url"], "https://pi.example.ts.net:8443")

    def test_env_values_are_quoted_when_needed(self):
        config = self.run_provision(
            CLANKA_GITHUB_MCP_ENABLED="true",
            CLANKA_GITHUB_MCP_TOKEN='token with space and "quote"',
        )
        self.assertEqual(config["mcp_servers"]["github"]["headers"]["Authorization"], "Bearer ${GITHUB_MCP_TOKEN}")
        text = self.env_file()
        self.assertIn('GITHUB_MCP_TOKEN="token with space and \\"quote\\""', text)

    def test_literal_dotenv_references_survive_a_round_trip(self):
        secret = 'sk-literal-${FOO}-and-$BAR-${BAZ:-qux}-with "space"'
        self.run_provision(
            CLANKA_GITHUB_MCP_ENABLED="true",
            CLANKA_GITHUB_MCP_TOKEN=secret,
        )
        text = self.env_file()
        raw_line = next(line for line in text.splitlines() if line.startswith("GITHUB_MCP_TOKEN="))
        # A literal ${NAME} in the credential must not remain expandable in
        # the raw file; ${:-$} resolves to the literal $ before the brace.
        self.assertNotIn("${FOO}", raw_line)
        self.assertIn("${:-$}{FOO}", raw_line)
        self.assertEqual(reference_dotenv_values(text)["GITHUB_MCP_TOKEN"], secret)

        # A second boot must be byte-idempotent, not double-escape.
        self.run_provision(
            CLANKA_GITHUB_MCP_ENABLED="true",
            CLANKA_GITHUB_MCP_TOKEN=secret,
        )
        self.assertEqual(self.env_file(), text)

    def test_bare_dollar_references_are_not_escaped(self):
        self.run_provision(
            CLANKA_GITHUB_MCP_ENABLED="true",
            CLANKA_GITHUB_MCP_TOKEN="token-$BAR-only",
        )
        text = self.env_file()
        self.assertIn("GITHUB_MCP_TOKEN=token-$BAR-only", text)
        self.assertEqual(reference_dotenv_values(text)["GITHUB_MCP_TOKEN"], "token-$BAR-only")

    @unittest.skipUnless(pinned_core_available(), "pinned clanka/core:dev image is unavailable")
    def test_literal_references_match_the_pinned_dotenv_parser(self):
        secret = 'sk-literal-${FOO}-$BAR-${BAZ:-qux}-with "space" and \\backslash'
        self.run_provision(
            CLANKA_GITHUB_MCP_ENABLED="true",
            CLANKA_GITHUB_MCP_TOKEN=secret,
        )
        text = self.env_file()
        script = (
            "import io, json, sys\n"
            "from pathlib import Path\n"
            "from dotenv import dotenv_values\n"
            "sys.path.insert(0, '/opt/hermes')\n"
            "from hermes_cli.env_loader import _parse_dotenv_file, _resolve_dotenv_assignments\n"
            "text = sys.stdin.read()\n"
            "Path('/tmp/provision-check.env').write_text(text, encoding='utf-8')\n"
            "raw = dotenv_values(stream=io.StringIO(text))\n"
            "assignments = _parse_dotenv_file(Path('/tmp/provision-check.env'))\n"
            "resolved = _resolve_dotenv_assignments(assignments, {}, override=True)\n"
            "print(json.dumps({\n"
            "    'dotenv_values': raw.get('GITHUB_MCP_TOKEN'),\n"
            "    'hermes_loader': resolved.get('GITHUB_MCP_TOKEN'),\n"
            "}))\n"
        )
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                "--entrypoint",
                "/opt/hermes/.venv/bin/python",
                "clanka/core:dev",
                "-c",
                script,
            ],
            input=text,
            text=True,
            capture_output=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        got = json.loads(result.stdout)
        self.assertEqual(got["dotenv_values"], secret)
        self.assertEqual(got["hermes_loader"], secret)


if __name__ == "__main__":
    unittest.main()
