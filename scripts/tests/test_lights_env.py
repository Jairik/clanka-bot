"""Tests for the shared private-Compose lights registry helpers."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("lights_env", ROOT / "scripts" / "lights_env.py")
assert SPEC is not None and SPEC.loader is not None
env = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = env
SPEC.loader.exec_module(env)


class AssignmentTests(unittest.TestCase):
    def test_single_quoted_json_and_escaping(self):
        line = env.assignment([{"name": "O'Brien $desk", "address": "AA:BB:CC:DD:EE:FF"}])
        self.assertTrue(line.startswith(env.KEY + "='"))
        self.assertNotIn("O'Brien", line)
        payload = line.split("=", 1)[1][1:-1]
        self.assertEqual(
            json.loads(payload),
            [{"name": "O'Brien $desk", "address": "AA:BB:CC:DD:EE:FF"}],
        )

    def test_replace_preserves_other_lines_and_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("A=1\n" + env.assignment([{"name": "old"}]) + "\nB=2\n")
            os.chmod(path, 0o640)
            env.write_assignment(path, env.assignment([{"name": "new"}]))
            self.assertEqual(path.read_text(), "A=1\n" + env.assignment([{"name": "new"}]) + "\nB=2\n")
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_openrgb_is_optional(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("A=1\n")
            self.assertEqual(env.read_openrgb(path), [])
            path.write_text(env.assignment([{"host": "100.64.0.2"}], env.OPENRGB_KEY) + "\n")
            self.assertEqual(env.read_openrgb(path), [{"host": "100.64.0.2"}])

    def test_backup_keeps_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("A=1\n")
            os.chmod(path, 0o600)
            copy = env.backup(path)
            self.assertEqual(copy.read_text(), "A=1\n")
            self.assertEqual(copy.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
