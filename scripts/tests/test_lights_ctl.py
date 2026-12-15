"""Tests for the Pi-side JSON lights helper used by the TUI."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location("lights_ctl", ROOT / "scripts" / "lights-ctl.py")
assert SPEC is not None and SPEC.loader is not None
ctl = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ctl
SPEC.loader.exec_module(ctl)

from lights_env import assignment  # noqa: E402


BLE = [{"address": "AA:BB:CC:DD:EE:FF", "name": "Lotus", "protocol": "lotus"}]
RGB = [
    {
        "host": "100.64.0.2",
        "port": 6742,
        "name": "PC case",
        "controller": "ASRock",
    }
]


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.env = Path(self.directory.name) / ".env"
        self.env.write_text(
            "A=1\n"
            + assignment(BLE)
            + "\n"
            + assignment(RGB, "CLANKA_LIGHTS_OPENRGB_DEVICES")
            + "\nB=2\n",
            encoding="utf-8",
        )
        os.chmod(self.env, 0o600)
        self.real_reload = ctl.reload_lights
        self.patches = [
            unittest.mock.patch.object(ctl, "ENV", self.env),
            unittest.mock.patch.object(ctl, "mcp_call", self.mcp),
            unittest.mock.patch.object(ctl, "reload_lights"),
        ]
        for patch in self.patches:
            patch.start()
        self.reload = ctl.reload_lights

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.directory.cleanup()

    def mcp(self, tool, arguments):
        return {
            "isError": False,
            "text": "2 saved light(s): Lotus (lotus), Desktop RGB (openrgb).",
        }

    def test_list_includes_both_transports(self):
        reply, code = ctl.list_devices()
        self.assertEqual(code, 0)
        self.assertEqual(
            reply["devices"],
            [{"name": "Lotus", "protocol": "lotus"}, {"name": "PC case", "protocol": "openrgb"}],
        )

    def test_rename_openrgb_updates_only_that_line(self):
        self.reload.side_effect = None
        reply, code = ctl.rename_light(
            argparse.Namespace(device="PC case", name="Desktop RGB")
        )
        self.assertEqual(code, 0)
        self.assertIn("Desktop RGB", reply["message"])
        text = self.env.read_text()
        self.assertIn("Desktop RGB", text)
        self.assertIn("Lotus", text)
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(list(self.env.parent.glob(".env.bak-*"))), 1)

    def test_rename_failure_restores_the_private_file(self):
        before = self.env.read_text()
        self.reload.side_effect = ctl.CtlError("reload failed")
        with self.assertRaises(ctl.CtlError):
            ctl.rename_light(argparse.Namespace(device="Lotus", name="Lamp"))
        self.assertEqual(self.env.read_text(), before)

    def test_rename_rejects_duplicate_name(self):
        with self.assertRaises(ctl.CtlError):
            ctl.rename_light(argparse.Namespace(device="Lotus", name="PC case"))

    def test_reload_pins_the_running_image_tag(self):
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            if "ps" in command:
                return unittest.mock.Mock(returncode=0, stdout="container-id\n", stderr="")
            if "inspect" in command:
                return unittest.mock.Mock(
                    returncode=0, stdout="clanka/lights:key-abc\n", stderr=""
                )
            return unittest.mock.Mock(returncode=0, stdout="", stderr="")

        with unittest.mock.patch("subprocess.run", side_effect=run):
            self.real_reload()
        up = calls[-1]
        self.assertIn("--no-build", up[0])
        self.assertIn("--force-recreate", up[0])
        self.assertEqual(up[1]["env"]["CLANKA_TAG_LIGHTS"], "key-abc")


class PresetCommandTests(unittest.TestCase):
    """lights-ctl presets/preset against a stub of the web API."""

    def setUp(self):
        import http.server
        import threading

        test = self
        self.posts: list[tuple[str, dict, str]] = []
        self.lights = {"presetsEnabled": True, "presets": [{"name": "Night", "lights": {"Lotus": {"power": "off"}}}]}
        self.preset_reply = {"ok": True, "text": "Preset Night sent."}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, payload):
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.reply(test.lights)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test.posts.append((self.path, body, self.headers["Content-Type"]))
                self.reply(test.preset_reply)

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        patcher = unittest.mock.patch.dict(os.environ, {"CLANKA_LIGHTS_WEB_PORT": str(self.server.server_port)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_presets_lists_saved_presets(self):
        reply, code = ctl.list_presets()
        self.assertEqual(code, 0)
        self.assertEqual([p["name"] for p in reply["presets"]], ["Night"])

    def test_presets_disabled_is_an_error(self):
        self.lights = {"presetsEnabled": False, "presets": []}
        with self.assertRaises(ctl.CtlError):
            ctl.list_presets()

    def test_preset_posts_json(self):
        reply, code = ctl.apply_preset(argparse.Namespace(name="Night"))
        self.assertEqual(code, 0)
        self.assertEqual(reply["message"], "Preset Night sent.")
        self.assertEqual(self.posts, [("/api/preset", {"name": "Night"}, "application/json")])

    def test_preset_failure_exits_nonzero(self):
        self.preset_reply = {"ok": False, "text": "unknown preset"}
        reply, code = ctl.apply_preset(argparse.Namespace(name="Nope"))
        self.assertEqual(code, 1)
        self.assertEqual(reply["error"], "unknown preset")

    def test_service_down_is_reported(self):
        self.server.shutdown()
        self.server.server_close()
        with unittest.mock.patch.dict(os.environ, {"CLANKA_LIGHTS_WEB_PORT": "1"}):
            with self.assertRaisesRegex(ctl.CtlError, "unavailable"):
                ctl.list_presets()


if __name__ == "__main__":
    unittest.main()
