"""Test bootstrap for the alarm plugin.

The plugin directory is imported as the package ``alarm_plugin`` (its ``__init__`` uses relative
imports), so every module under test is ``alarm_plugin.clanka_alarm.*``.

Safety: every test runs with a stub ``paplay``/``pacat``/``ffmpeg``/``clanka-say``/``hermes`` first on
PATH, so nothing can make a sound or reach a real Hermes. Player tests overwrite those stubs.
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import stat
import sys
import threading
import time
import types
import urllib.error
import urllib.request
import wave
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

PACKAGE = "alarm_plugin"
_ROOT = Path(__file__).resolve().parents[1]

# ``python -m pytest`` puts the cwd (the plugin dir) on sys.path; keep ``clanka_alarm`` reachable only
# through the package alias so there is a single copy of each module.
sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != _ROOT]


def _load_plugin_package():
    if PACKAGE in sys.modules:
        return sys.modules[PACKAGE]
    spec = importlib.util.spec_from_file_location(PACKAGE, _ROOT / "__init__.py",
                                                  submodule_search_locations=[str(_ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = module
    spec.loader.exec_module(module)
    return module


_load_plugin_package()

from alarm_plugin.clanka_alarm import daemon as daemon_mod  # noqa: E402
from alarm_plugin.clanka_alarm import debrief as debrief_mod  # noqa: E402
from alarm_plugin.clanka_alarm import settings as settings_mod  # noqa: E402

NY = ZoneInfo("America/New_York")
# A Monday morning, ten minutes before a 07:00 alarm.
T0 = datetime(2026, 12, 14, 6, 50, tzinfo=NY)

STUB_NAMES = ("paplay", "pacat", "ffmpeg", "clanka-say", "hermes")


def _write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class Sandbox:
    def __init__(self, root: Path):
        self.root = root
        self.home = root / "hermes"
        self.data = root / "data"
        self.bin = root / "stubbin"
        self.log = root / "stub.log"

    def stub(self, name: str, body: str) -> None:
        """Replace stub ``name`` with a shell script; ``$LOG`` is the shared argv log."""
        _write_exec(self.bin / name, f"#!/bin/sh\nLOG={self.log}\n{body}\n")

    def log_lines(self, prefix: str = "") -> list[str]:
        try:
            lines = self.log.read_text().splitlines()
        except FileNotFoundError:
            return []
        return [ln for ln in lines if ln.startswith(prefix)]


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch) -> Sandbox:
    box = Sandbox(tmp_path)
    for d in (box.home, box.data, box.bin):
        d.mkdir()
    for name in STUB_NAMES:  # harmless by default: log and exit
        box.stub(name, f'echo "{name} $*" >> "$LOG"\nexit 0')
    # A fake audio server: these devices "exist", so a configured sink or source is used as-is.
    box.stub("pactl", 'case "$*" in\n'
             '  *sinks*) printf "1\\tspeakers\\tPipeWire\\n2\\thdmi\\tPipeWire\\n3\\tclanka_aec_sink\\tPipeWire\\n" ;;\n'
             '  *sources*) printf "1\\tmic\\tPipeWire\\n2\\tclanka_aec_source\\tPipeWire\\n" ;;\n'
             'esac')
    from alarm_plugin.clanka_alarm import player as player_mod
    player_mod._DEVICES.clear()
    monkeypatch.setenv("HERMES_HOME", str(box.home))
    monkeypatch.setenv("CLANKA_ALARM_DATA", str(box.data))
    monkeypatch.setenv("PATH", f"{box.bin}{os.pathsep}{os.environ.get('PATH', '')}")
    for var in ("CLANKA_ALARM_URL", "PULSE_SERVER", "TZ"):
        monkeypatch.delenv(var, raising=False)
    return box


@pytest.fixture
def write_settings(sandbox):
    """Write settings.json (timezone pinned to New York) with an old mtime so the daemon sees edits."""
    def write(**updates):
        path = sandbox.data / "settings.json"
        current = json.loads(path.read_text()) if path.exists() else {"timezone": "America/New_York"}
        current.update(updates)
        path.write_text(json.dumps(current))
        old = time.time() - 1000
        os.utime(path, (old, old))
    return write


class FakeClock:
    def __init__(self, when: datetime = T0):
        self.t = when.timestamp()

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> float:
        self.t += seconds
        return self.t

    def set(self, when: datetime) -> None:
        self.t = when.timestamp()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def cfg() -> dict:
    return {**settings_mod.DEFAULTS, "timezone": "America/New_York"}


@pytest.fixture
def make_book(tmp_path, clock, cfg):
    from alarm_plugin.clanka_alarm.book import AlarmBook

    def make(path=None, *, clk=None):
        return AlarmBook(path or tmp_path / "alarms.json", tz=NY, settings=lambda: cfg, clock=clk or clock)
    return make


@pytest.fixture
def book(make_book):
    return make_book()


@pytest.fixture
def make_wav():
    def make(seconds: float = 0.5, rate: int = 8000) -> bytes:
        import io
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(b"\x00\x10" * int(rate * seconds))
        return buf.getvalue()
    return make


class FakePlayer:
    """Implements the slice of ``Player`` the service uses; records everything, plays nothing."""

    def __init__(self):
        self.sessions: list = []      # every ring(session) call, None included
        self.fades: list = []         # the fade passed with each ring() call
        self.pauses: list[float] = []
        self.playing = False
        self.backend = "fake"
        self.sink = ""
        self.last_error = None
        self._current = None
        self.shut = False

    def ring(self, session, fade=None):
        self.sessions.append(session)
        self.fades.append(fade)
        self._current = session

    def pause(self, seconds):
        self.pauses.append(seconds)
        return float(seconds)

    def paused_for(self):
        return self.pauses[-1] if self.pauses else 0.0

    def current_key(self):
        return self._current.key if self._current else None

    def shutdown(self):
        self.shut = True


@pytest.fixture
def fake_player() -> FakePlayer:
    return FakePlayer()


class FakeEars:
    """Stands in for ``StopListener``: records start/stop; tests call ``hear()`` to simulate a phrase."""

    def __init__(self):
        self.on_heard = None
        self.starts = 0
        self.stops = 0
        self.listening = False
        self.source = "clanka_aec_source"
        self.last_heard = None
        self.last_error = None

    @staticmethod
    def problem(cfg):
        return None

    def start(self):
        self.starts += 1
        self.listening = True

    def stop(self):
        self.stops += 1
        self.listening = False

    def hear(self, action, phrase=None):
        self.last_heard = phrase or action
        self.on_heard(action, phrase or action)


@pytest.fixture
def fake_ears() -> FakeEars:
    return FakeEars()


class Harness:
    """An ``AlarmService`` + HTTP server on 127.0.0.1:<free port> with fake clock, player, ask and say."""

    def __init__(self, service, server, clock, player):
        self.service, self.server, self.clock, self.player = service, server, clock, player
        self.base = f"http://127.0.0.1:{server.server_address[1]}"
        self.ask_text = "Good morning. Sunny and 40 today."
        self.ask_error: Exception | None = None
        self.ask_calls: list[str] = []
        self.say_calls: list[str] = []
        self.say_event = threading.Event()
        self.sleeps: list[float] = []

    def call(self, method, path, body=None, *, headers=None, raw=None, client=True):
        hdrs = {"Accept": "application/json"}
        if client:
            hdrs["X-Alarm-Client"] = "1"
        data = raw
        if raw is None and (body is not None or method != "GET"):
            data = json.dumps(body or {}).encode()
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            payload, status = exc.read(), exc.code
        try:
            return status, json.loads(payload or b"{}")
        except ValueError:
            return status, payload

    def tick(self, advance: float = 0.0) -> None:
        """Move the fake clock and run one scheduler pass."""
        self.clock.advance(advance)
        with self.service.lock:
            self.service._tick_locked()

    def add(self, when, **fields):
        status, body = self.call("POST", "/api/alarms", {"when": when, **fields})
        assert status == 201, body
        return body["alarm"]

    def ringing(self):
        return self.call("GET", "/api/state")[1]["ringing"]

    def wait_say(self, timeout=5.0) -> bool:
        return self.say_event.wait(timeout)


@pytest.fixture
def harness(sandbox, write_settings, clock, fake_player, fake_ears, monkeypatch):
    write_settings()
    h_box: dict = {}

    def ask(prompt, cfg):
        h = h_box["h"]
        h.ask_calls.append(prompt)
        if h.ask_error is not None:
            raise h.ask_error
        return h.ask_text

    def say(text, cfg):
        h = h_box["h"]
        h.say_calls.append(text)
        h.say_event.set()

    service = daemon_mod.AlarmService(clock=clock, player=fake_player, ask=ask, say=say, watch_wake=False, ears=fake_ears)
    fake_ears.on_heard = service._on_heard
    server = daemon_mod.make_server(service, "127.0.0.1", 0)
    h = Harness(service, server, clock, fake_player)
    h_box["h"] = h
    # The speak path waits 2.5 s before talking; record the delay instead of sleeping it.
    shim = types.SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=lambda s: h.sleeps.append(s))
    monkeypatch.setattr(debrief_mod, "time", shim)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield h
    server.shutdown()
    server.server_close()
    service.shutdown()
    thread.join(timeout=3)


@pytest.fixture
def plugin(harness, monkeypatch):
    """The plugin package, pointed at the in-process server."""
    monkeypatch.setenv("CLANKA_ALARM_URL", harness.base)
    return sys.modules[PACKAGE]


@pytest.fixture
def closed_port_url() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"
