"""Provisioning tests for the T-04 integration opt-ins.

These run against a temporary Hermes home and the committed core/ tree; no
container, credential, network or real recipient is involved. They pin the
rule that a legacy environment name alone cannot register an integration.
"""

from __future__ import annotations

import stat
import sys
import tempfile
import unittest
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CORE))

from ruamel.yaml import YAML  # noqa: E402

import provision  # noqa: E402

SOURCE = CORE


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


if __name__ == "__main__":
    unittest.main()
