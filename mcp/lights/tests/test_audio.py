"""AudioProbe tests with a fake pactl executable; no host audio is touched."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lights.audio import AudioProbe, DEFAULT_SINK  # noqa: E402


def make_pactl(directory: str, body: str) -> str:
    path = Path(directory) / "pactl"
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def sink_json(state: str, name: str = DEFAULT_SINK) -> str:
    return json.dumps([{"name": name, "state": state}])


class AudioProbeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def script(self, body: str) -> str:
        return make_pactl(self.tmp.name, body)

    async def test_only_running_is_playing(self):
        for state, want in (("RUNNING", True), ("IDLE", False), ("SUSPENDED", False)):
            with self.subTest(state=state):
                pactl = self.script(f"printf '%s' '{sink_json(state)}'")
                probe = AudioProbe(pactl=pactl)
                self.assertIs(await probe.playing(), want)

    async def test_missing_sink_fails_open_as_idle(self):
        pactl = self.script(f"printf '%s' '{sink_json('RUNNING', 'some_other_sink')}'")
        probe = AudioProbe(pactl=pactl)
        self.assertFalse(await probe.playing())

    async def test_empty_sink_disables_probe(self):
        pactl = self.script("exit 7")
        probe = AudioProbe("", pactl=pactl)
        self.assertFalse(await probe.playing())

    async def test_failures_return_idle_without_raising(self):
        cases = {
            "missing executable": "/nonexistent/pactl",
            "nonzero": self.script("exit 2"),
            "invalid json": self.script("printf '%s' 'not json'"),
            "not a list": self.script("printf '%s' '{}'"),
        }
        for label, pactl in cases.items():
            with self.subTest(label=label):
                probe = AudioProbe(pactl=pactl)
                self.assertFalse(await probe.playing())

    async def test_timeout_returns_idle_quickly(self):
        pactl = self.script("sleep 5")
        probe = AudioProbe(pactl=pactl, timeout=0.05)
        started = time.monotonic()
        self.assertFalse(await probe.playing())
        self.assertLess(time.monotonic() - started, 1.0)

    async def test_result_is_cached_for_the_ttl(self):
        counter = Path(self.tmp.name) / "calls"
        pactl = self.script(
            f"echo x >> '{counter}'\nprintf '%s' '{sink_json('RUNNING')}'"
        )
        now = [100.0]
        probe = AudioProbe(pactl=pactl, ttl=1.0, clock=lambda: now[0])
        self.assertTrue(await probe.playing())
        self.assertTrue(await probe.playing())
        self.assertEqual(counter.read_text().count("x"), 1)
        now[0] += 1.1
        self.assertTrue(await probe.playing())
        self.assertEqual(counter.read_text().count("x"), 2)


if __name__ == "__main__":
    unittest.main()
