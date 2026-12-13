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


if __name__ == "__main__":
    unittest.main()
