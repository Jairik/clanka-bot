"""Tests for the SSH-side TUI command construction and reply parsing."""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("lights_tui", ROOT / "scripts" / "lights-tui.py")
assert SPEC is not None and SPEC.loader is not None
tui = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = tui
SPEC.loader.exec_module(tui)


class CommandTests(unittest.TestCase):
    def test_remote_command_quotes_directory_and_arguments(self):
        argv = tui.remote_argv(
            "rbpi@pi", "/home/rbpi/clanka bot", ["set", "--value", "O'Brien"], False, "ssh"
        )
        self.assertEqual(argv[:5], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"])
        self.assertIn("cd '/home/rbpi/clanka bot'", argv[-1])
        self.assertIn("'O'\"'\"'Brien'", argv[-1])

    def test_local_command_uses_helper(self):
        argv = tui.remote_argv("unused", "unused", ["list"], True, "ssh")
        self.assertEqual(argv[-1], "list")
        self.assertTrue(argv[0].endswith("python3") or "python" in argv[0])
        self.assertTrue(argv[1].endswith("lights-ctl.py"))

    def test_parse_reply(self):
        self.assertEqual(tui.parse_reply('noise\n{"ok":true,"devices":[]}\n'), {"ok": True, "devices": []})
        with self.assertRaises(tui.RemoteError):
            tui.parse_reply("not json")


class RemoteTests(unittest.TestCase):
    def test_nonzero_reply_still_reaches_the_app(self):
        proc = unittest.mock.Mock(returncode=1, stdout='{"ok":false,"error":"nope"}', stderr="")
        with unittest.mock.patch("subprocess.run", return_value=proc):
            reply = tui.Remote("host", "dir").call("set", "--operation", "power", "--value", "on")
        self.assertEqual(reply, {"ok": False, "error": "nope"})

    def test_missing_output_is_a_remote_error(self):
        proc = unittest.mock.Mock(returncode=255, stdout="", stderr="ssh: connection refused")
        with unittest.mock.patch("subprocess.run", return_value=proc):
            with self.assertRaisesRegex(tui.RemoteError, "connection refused"):
                tui.Remote("host", "dir").list()

    def test_app_target_uses_selected_name(self):
        app = tui.App(unittest.mock.Mock())
        app.devices = [{"name": "Lotus", "protocol": "lotus"}]
        self.assertEqual(app.target(), "Lotus")
        app.target_all = True
        self.assertEqual(app.target(), "")


if __name__ == "__main__":
    unittest.main()
