from __future__ import annotations

import json
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from alarm_plugin.clanka_alarm import daemon as daemon_mod
from alarm_plugin.clanka_alarm import lights as lights_mod
from alarm_plugin.clanka_alarm import settings as settings_mod
from alarm_plugin.clanka_alarm import timeparse
from alarm_plugin.clanka_alarm.book import AlarmBook, BookError
from alarm_plugin.clanka_alarm.timeparse import ZoneInfo

NY = ZoneInfo("America/New_York")


# --- fake lights service ------------------------------------------------------------------------


class FakeLights:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.requests: list[dict[str, Any]] = []
        self.effects: dict[str, dict[str, Any]] = {}
        self.active: str | None = None
        self.presets = ["warm", "night"]
        self.modes = ["rainbow", "pulse", "strobe"]
        self.prepares: list[int] = []
        self.require_token: str | None = None
        self.fail_status: int | None = None
        self.fail_error = "service unavailable"
        self.delay = 0.0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, status: int, payload: Any) -> None:
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    body = None
                parsed = urllib.parse.urlparse(self.path)
                query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                auth = self.headers.get("Authorization")
                with fake.lock:
                    fake.requests.append({"method": method, "path": parsed.path, "query": query,
                                          "body": body, "auth": auth})
                    delay, status = fake.delay, fake.fail_status
                if delay:
                    time.sleep(delay)
                if status:
                    self._send(status, {"error": fake.fail_error})
                    return
                if fake.require_token is not None and auth != f"Bearer {fake.require_token}":
                    self._send(401, {"error": "unauthorized"})
                    return
                path = parsed.path
                if method == "GET" and path == "/v1/effects":
                    with fake.lock:
                        effects = [{"owner": owner, **spec} for owner, spec in fake.effects.items()]
                        reply = {"effects": effects, "active": fake.active, "presets": list(fake.presets),
                                 "modes": list(fake.modes), "baseline_known": True}
                    self._send(200, reply)
                elif method == "PUT" and path.startswith("/v1/effects/"):
                    owner = urllib.parse.unquote(path[len("/v1/effects/"):])
                    if not isinstance(body, dict):
                        self._send(400, {"error": "bad body"})
                        return
                    with fake.lock:
                        changed = fake.effects.get(owner) != body
                        if changed:
                            fake.effects[owner] = dict(body)
                            fake.active = owner
                    self._send(200, {"ok": True, "changed": changed})
                elif method == "DELETE" and path.startswith("/v1/effects/"):
                    owner = urllib.parse.unquote(path[len("/v1/effects/"):])
                    with fake.lock:
                        old = fake.effects.pop(owner, None)
                        changed = old is not None
                        if fake.active == owner:
                            fake.active = next(reversed(fake.effects), None) if fake.effects else None
                    self._send(200, {"ok": True, "changed": changed})
                elif method == "POST" and path == "/v1/prepare":
                    seconds = body.get("seconds") if isinstance(body, dict) else None
                    if not isinstance(seconds, int) or not 1 <= seconds <= 600:
                        self._send(400, {"error": "seconds must be 1..600"})
                        return
                    with fake.lock:
                        fake.prepares.append(seconds)
                    self._send(200, {"ok": True})
                else:
                    self._send(404, {"error": "not found"})

            def do_GET(self) -> None:  # noqa: N802
                self._handle("GET")

            def do_PUT(self) -> None:  # noqa: N802
                self._handle("PUT")

            def do_POST(self) -> None:  # noqa: N802
                self._handle("POST")

            def do_DELETE(self) -> None:  # noqa: N802
                self._handle("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def reqs(self, method: str | None = None, path: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            out = list(self.requests)
        if method is not None:
            out = [r for r in out if r["method"] == method]
        if path is not None:
            out = [r for r in out if r["path"] == path]
        return out

    def effect(self, owner: str) -> dict[str, Any] | None:
        with self.lock:
            return dict(self.effects[owner]) if owner in self.effects else None

    def owner_path(self, owner: str) -> str:
        return "/v1/effects/" + owner


@pytest.fixture
def fake_lights():
    srv = FakeLights()
    yield srv
    srv.close()


def wait_until(pred, timeout: float = 3.0, message: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.01)
    assert pred(), message


def configure(sandbox, write_settings, fake_lights, token: str = "sekret-token", **extra):
    fake_lights.require_token = token
    (sandbox.home / ".env").write_text(f"LIGHTS_MCP_TOKEN={token}\n")
    write_settings(lights_url=fake_lights.url, **extra)


def ring_one(h, when="10m", **fields):
    alarm = h.add(when, **fields)
    h.tick(alarm["due"] - h.clock())
    return alarm


# --- desired-state computation ------------------------------------------------------------------


class TinyAlarm:
    def __init__(self, **kw):
        self.id = kw.pop("id", "abcd")
        self.kind = kw.pop("kind", "alarm")
        self.enabled = kw.pop("enabled", True)
        self.state = kw.pop("state", "pending")
        self.lights = kw.pop("lights", None)
        self.sunrise_minutes = kw.pop("sunrise_minutes", None)
        self.occurrence = kw.pop("occurrence", 100000.0)
        self.due = kw.pop("due", self.occurrence)
        for key, value in kw.items():
            setattr(self, key, value)


def cfg(**updates):
    return {**settings_mod.DEFAULTS, **updates}


def test_desired_for_ringing_prefers_ring_scene_then_sunrise():
    c = cfg()
    ringing = TinyAlarm(state="ringing", lights="pulse", sunrise_minutes=20)
    assert lights_mod.desired_for(ringing, c, 100000) == {"kind": "scene", "scene": "pulse"}
    no_scene = TinyAlarm(state="ringing", lights="none", sunrise_minutes=20)
    assert lights_mod.desired_for(no_scene, c, 100000) == {"kind": "scene", "scene": "sunrise-end"}
    bare = TinyAlarm(state="ringing", lights="none", sunrise_minutes=0)
    assert lights_mod.desired_for(bare, c, 100000) is None


def test_desired_for_uses_settings_defaults_by_kind():
    c = cfg(alarm_lights="rainbow", timer_lights="strobe", sunrise_minutes=15)
    clock_alarm = TinyAlarm(kind="alarm", state="ringing", lights=None, sunrise_minutes=None)
    assert lights_mod.desired_for(clock_alarm, c, 100000) == {"kind": "scene", "scene": "rainbow"}
    timer = TinyAlarm(kind="timer", state="ringing", lights=None, sunrise_minutes=None, occurrence=0, due=0)
    assert lights_mod.desired_for(timer, c, 100000) == {"kind": "scene", "scene": "strobe"}
    assert lights_mod.sunrise_for(timer, c) == 0


def test_desired_for_snoozed_keeps_lights_only_with_sunrise():
    c = cfg()
    sun = TinyAlarm(state="snoozed", lights="pulse", sunrise_minutes=20)
    assert lights_mod.desired_for(sun, c, 100000) == {"kind": "scene", "scene": "sunrise-end"}
    plain = TinyAlarm(state="snoozed", lights="pulse", sunrise_minutes=0)
    assert lights_mod.desired_for(plain, c, 100000) is None
    disabled = TinyAlarm(state="snoozed", enabled=False, sunrise_minutes=20)
    assert lights_mod.desired_for(disabled, c, 100000) is None


def test_desired_for_pending_sunrise_window():
    c = cfg()
    alarm = TinyAlarm(state="pending", sunrise_minutes=20, occurrence=100000.0, due=100000.0)
    start = 100000.0 - 20 * 60
    assert lights_mod.desired_for(alarm, c, start - 1) is None
    assert lights_mod.desired_for(alarm, c, start) == {"kind": "sunrise", "start": start, "end": 100000.0}
    assert lights_mod.desired_for(alarm, c, 100000.0 - 1) == {"kind": "sunrise", "start": start, "end": 100000.0}
    assert lights_mod.desired_for(alarm, c, 100000.0) is None
    alarm.enabled = False
    assert lights_mod.desired_for(alarm, c, 100000.0 - 60) is None
    alarm.enabled = True
    alarm.kind = "timer"
    assert lights_mod.desired_for(alarm, c, 100000.0 - 60) is None


def test_desired_effects_and_owners():
    c = cfg()
    a = TinyAlarm(id="aaaa", state="ringing", lights="pulse")
    b = TinyAlarm(id="bbbb", state="pending")
    assert lights_mod.desired_effects([a, b], c, 100000) == {
        "alarm-aaaa": {"kind": "scene", "scene": "pulse"}}


def test_preconnect_window_and_restore_choices():
    c = cfg(lights_preconnect_seconds=30)
    alarm = TinyAlarm(state="pending", lights="pulse", due=100000.0)
    assert lights_mod.preconnect_seconds_for(alarm, c, 100000.0 - 31) is None
    assert lights_mod.preconnect_seconds_for(alarm, c, 100000.0 - 30) == 90
    assert lights_mod.preconnect_seconds_for(alarm, cfg(), 100000.0 - 30) == 90
    alarm.lights = "none"
    assert lights_mod.preconnect_seconds_for(alarm, c, 100000.0 - 30) is None
    alarm.sunrise_minutes = 10
    assert lights_mod.preconnect_seconds_for(alarm, c, 100000.0 - 30) == 90
    alarm.state = "ringing"
    assert lights_mod.preconnect_seconds_for(alarm, c, 100000.0 - 30) is None
    assert lights_mod.restore_for(cfg(), True) == "sunrise-end"
    assert lights_mod.restore_for(cfg(), False) == "baseline"
    assert lights_mod.restore_for(cfg(lights_after="baseline"), True) == "baseline"
    assert lights_mod.restore_for(cfg(lights_after="preset:bedtime"), False) == "preset:bedtime"


# --- book fields and validation -----------------------------------------------------------------


def test_book_persists_lights_and_sunrise(make_book, clock, tmp_path):
    path = tmp_path / "alarms.json"
    book = make_book(path)
    alarm = book.add(timeparse.parse("7:00", now=book.now_dt(), tz=NY), lights="pulse", sunrise_minutes=20)
    assert (alarm.lights, alarm.sunrise_minutes) == ("pulse", 20)
    info = book.describe(alarm)
    assert info["lights"] == "pulse" and info["sunrise_minutes"] == 20
    assert info["lights_effective"] == "pulse" and info["sunrise_effective"] == 20
    loaded = make_book(path)
    again = loaded.alarms[alarm.id]
    assert (again.lights, again.sunrise_minutes) == ("pulse", 20)
    loaded.update(alarm.id, lights="#00FF00", sunrise_minutes=0)
    assert (again.lights, again.sunrise_minutes) == ("#00ff00", 0)
    loaded.update(alarm.id, lights=None, sunrise_minutes=None)
    assert (again.lights, again.sunrise_minutes) == (None, None)


def test_book_rejects_bad_lights_and_timer_sunrise(book, clock):
    schedule = timeparse.parse("10m", now=book.now_dt(), tz=NY)
    for bad in ("disco", "#12345", "preset:", "preset:../x"):
        with pytest.raises(BookError, match="lights"):
            book.add(schedule, lights=bad)
    assert not book.alarms
    with pytest.raises(BookError, match="sunrise"):
        book.add(schedule, sunrise_minutes=20)
    assert not book.alarms
    with pytest.raises(BookError, match="sunrise"):
        book.add(schedule, sunrise_minutes=121)
    allowed = book.add(schedule, lights="none", sunrise_minutes=0)
    assert allowed.lights == "none" and allowed.sunrise_minutes is None
    with pytest.raises(BookError, match="sunrise"):
        book.update(allowed.id, sunrise_minutes=10)
    alarm = book.add(timeparse.parse("7:00", now=book.now_dt(), tz=NY), sunrise_minutes=20)
    book.update(alarm.id, schedule=schedule)       # moving a clock alarm to a timer drops sunrise
    assert alarm.kind == "timer" and alarm.sunrise_minutes is None


# --- daemon + lights service integration --------------------------------------------------------


def test_ringing_alarm_puts_scene_and_state_reports_lights(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights)
    alarm = ring_one(harness, "10m", label="pasta", lights="pulse")
    owner = "alarm-" + alarm["id"]
    wait_until(lambda: fake_lights.effect(owner) == {"kind": "scene", "scene": "pulse"})
    assert fake_lights.reqs("PUT")[-1]["auth"] == "Bearer sekret-token"
    status, state = harness.call("GET", "/api/state")
    assert status == 200
    lights = state["lights"]
    assert lights["enabled"] is True and lights["ok"] is True and lights["error"] is None
    assert "warm" in lights["scenes"]["presets"] and "pulse" in lights["scenes"]["modes"]


def test_sunrise_is_put_at_start_and_reasserted_every_30s(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights)
    alarm = harness.add("8:00", sunrise_minutes=20, lights="pulse", debrief=False)
    owner = "alarm-" + alarm["id"]
    start = alarm["due"] - 20 * 60
    harness.tick(start - harness.clock() - 1)
    time.sleep(0.15)
    assert fake_lights.effect(owner) is None
    harness.tick(1)
    spec = {"kind": "sunrise", "start": start, "end": alarm["due"]}
    wait_until(lambda: fake_lights.effect(owner) == spec)
    puts = lambda: [r for r in fake_lights.reqs("PUT") if r["path"] == fake_lights.owner_path(owner)]
    assert len(puts()) == 1
    harness.tick(10)
    time.sleep(0.15)
    assert len(puts()) == 1
    harness.tick(20)
    wait_until(lambda: len(puts()) == 2)
    assert all(r["body"] == spec for r in puts())


def test_direct_client_put_is_idempotent(fake_lights):
    client = lights_mod.LightsClient(fake_lights.url, "tok")
    spec = {"kind": "scene", "scene": "pulse"}
    first = client.put_effect("alarm-x", spec)
    second = client.put_effect("alarm-x", spec)
    assert first and first["changed"] is True
    assert second and second["changed"] is False
    assert client.status["ok"] is True and client.status["error"] is None


@pytest.mark.parametrize("after, sunrise, expected", [
    ("", 20, "keep"), ("", 0, "baseline"), ("baseline", 20, "baseline"),  # "" + sunrise = warm white, keep
    ("keep", 0, "keep"), ("preset:bedtime", 20, "preset:bedtime"),
])
def test_dismiss_delete_restore_reason(harness, sandbox, write_settings, fake_lights,
                                       after, sunrise, expected):
    configure(sandbox, write_settings, fake_lights, lights_after=after, lights_preconnect_seconds=0)
    alarm = harness.add("8:00", lights="pulse", sunrise_minutes=sunrise or 0, debrief=False)
    owner = "alarm-" + alarm["id"]
    harness.tick(alarm["due"] - harness.clock())
    wait_until(lambda: fake_lights.effect(owner) == {"kind": "scene", "scene": "pulse"})
    status, body = harness.call("POST", "/api/dismiss", {"debrief": "none"})
    assert status == 200 and body["dismissed"]
    wait_until(lambda: fake_lights.effect(owner) is None)
    delete = [r for r in fake_lights.reqs("DELETE") if r["path"] == fake_lights.owner_path(owner)][-1]
    assert delete["query"]["restore"] == expected
    if not after and sunrise:
        # A pulsing ring scene settles on the sunrise's warm white before the effect is let go.
        puts = [r for r in fake_lights.reqs("PUT") if r["path"] == fake_lights.owner_path(owner)]
        assert puts[-1]["body"] == {"kind": "scene", "scene": "sunrise-end"}


def test_missed_after_ringing_uses_lights_after(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=0)
    alarm = harness.add("8:00", lights="pulse", sunrise_minutes=20, debrief=False)
    owner = "alarm-" + alarm["id"]
    harness.tick(alarm["due"] - harness.clock())
    wait_until(lambda: fake_lights.effect(owner) == {"kind": "scene", "scene": "pulse"})
    harness.tick(20 * 60)
    wait_until(lambda: fake_lights.effect(owner) is None)
    delete = [r for r in fake_lights.reqs("DELETE") if r["path"] == fake_lights.owner_path(owner)][-1]
    assert delete["query"]["restore"] == "keep"


def test_snooze_with_sunrise_keeps_lights_up_without_delete(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=0)
    alarm = harness.add("8:00", lights="pulse", sunrise_minutes=20, debrief=False)
    owner = "alarm-" + alarm["id"]
    harness.tick(alarm["due"] - harness.clock())
    wait_until(lambda: fake_lights.effect(owner) == {"kind": "scene", "scene": "pulse"})
    harness.call("POST", "/api/snooze", {"minutes": 5, "source": "test"})
    wait_until(lambda: fake_lights.effect(owner) == {"kind": "scene", "scene": "sunrise-end"})
    assert not [r for r in fake_lights.reqs("DELETE") if r["path"] == fake_lights.owner_path(owner)]


def test_snooze_without_sunrise_restores_baseline(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=0)
    alarm = harness.add("8:00", lights="pulse", debrief=False)
    owner = "alarm-" + alarm["id"]
    harness.tick(alarm["due"] - harness.clock())
    wait_until(lambda: fake_lights.effect(owner) == {"kind": "scene", "scene": "pulse"})
    harness.call("POST", "/api/snooze", {"minutes": 5, "source": "test"})
    wait_until(lambda: fake_lights.effect(owner) is None)
    delete = [r for r in fake_lights.reqs("DELETE") if r["path"] == fake_lights.owner_path(owner)][-1]
    assert delete["query"]["restore"] == "baseline"


def test_disable_during_sunrise_restores_baseline(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=0)
    alarm = harness.add("8:00", sunrise_minutes=20, debrief=False)
    owner = "alarm-" + alarm["id"]
    harness.tick(alarm["due"] - 20 * 60 - harness.clock())
    wait_until(lambda: (fake_lights.effect(owner) or {}).get("kind") == "sunrise")
    harness.call("POST", f"/api/alarms/{alarm['id']}", {"enabled": False, "source": "test"})
    wait_until(lambda: fake_lights.effect(owner) is None)
    delete = [r for r in fake_lights.reqs("DELETE") if r["path"] == fake_lights.owner_path(owner)][-1]
    assert delete["query"]["restore"] == "baseline"


def test_delete_and_skip_and_move_restore_baseline(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=0)
    alarm = harness.add("8:00", sunrise_minutes=20, debrief=False)
    owner = "alarm-" + alarm["id"]
    harness.tick(alarm["due"] - 20 * 60 - harness.clock())
    wait_until(lambda: (fake_lights.effect(owner) or {}).get("kind") == "sunrise")
    harness.call("POST", f"/api/alarms/{alarm['id']}", {"delete": True, "source": "test"})
    wait_until(lambda: fake_lights.effect(owner) is None)
    assert [r for r in fake_lights.reqs("DELETE") if r["path"] == fake_lights.owner_path(owner)][-1]["query"]["restore"] == "baseline"

    skipping = harness.add("8:30", repeat="daily", sunrise_minutes=20, debrief=False)
    skip_owner = "alarm-" + skipping["id"]
    harness.tick(skipping["due"] - 20 * 60 - harness.clock())
    wait_until(lambda: (fake_lights.effect(skip_owner) or {}).get("kind") == "sunrise")
    harness.call("POST", f"/api/alarms/{skipping['id']}", {"skip_next": True, "source": "test"})
    wait_until(lambda: fake_lights.effect(skip_owner) is None)
    assert [r for r in fake_lights.reqs("DELETE") if r["path"] == fake_lights.owner_path(skip_owner)][-1]["query"]["restore"] == "baseline"

    moving = harness.add("9:30", sunrise_minutes=20, debrief=False)
    move_owner = "alarm-" + moving["id"]
    harness.tick(moving["due"] - 20 * 60 - harness.clock())
    wait_until(lambda: (fake_lights.effect(move_owner) or {}).get("kind") == "sunrise")
    harness.call("POST", f"/api/alarms/{moving['id']}", {"when": "10:30am", "source": "test"})
    wait_until(lambda: fake_lights.effect(move_owner) is None)
    assert [r for r in fake_lights.reqs("DELETE") if r["path"] == fake_lights.owner_path(move_owner)][-1]["query"]["restore"] == "baseline"


def test_restart_cleans_stale_owners_and_resumes_desired_sunrise(sandbox, write_settings, clock,
                                                                 fake_player, fake_ears, fake_lights):
    write_settings(lights_url=fake_lights.url, timezone="America/New_York")
    fake_lights.require_token = "sekret-token"
    (sandbox.home / ".env").write_text("LIGHTS_MCP_TOKEN=sekret-token\n")
    path = sandbox.data / "alarms.json"
    local_cfg = settings_mod.load()
    book = AlarmBook(path, tz=NY, settings=lambda: local_cfg, clock=clock)
    alarm = book.add(timeparse.parse("7:00", now=book.now_dt(), tz=NY),
                     sunrise_minutes=20, debrief=False)
    owner = "alarm-" + alarm.id
    start = alarm.occurrence - 20 * 60
    with fake_lights.lock:
        fake_lights.effects = {
            "alarm-old": {"kind": "scene", "scene": "pulse"},
            "alarm-test": {"kind": "scene", "scene": "strobe"},
            owner: {"kind": "scene", "scene": "pulse"},
        }
    service = daemon_mod.AlarmService(clock=clock, player=fake_player, ask=lambda p, c: "x",
                                      say=lambda t, c: None, watch_wake=False, ears=fake_ears)
    try:
        wait_until(lambda: fake_lights.effect("alarm-old") is None and fake_lights.effect("alarm-test") is None)
        wait_until(lambda: fake_lights.effect(owner) == {
            "kind": "sunrise", "start": start, "end": alarm.occurrence})
    finally:
        service.shutdown()
    delete_restores = {r["path"]: r["query"].get("restore") for r in fake_lights.reqs("DELETE")}
    assert delete_restores["/v1/effects/alarm-old"] == "baseline"
    assert delete_restores["/v1/effects/alarm-test"] == "baseline"
    assert fake_lights.reqs("GET", "/v1/effects")


def test_preconnect_posts_once_per_occurrence(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=30)
    alarm = harness.add("8:00", lights="pulse", debrief=False)
    harness.tick(alarm["due"] - harness.clock() - 31)
    time.sleep(0.15)
    assert fake_lights.prepares == []
    harness.tick(1)
    wait_until(lambda: fake_lights.prepares == [90])
    harness.tick(5)
    time.sleep(0.15)
    assert fake_lights.prepares == [90]


def test_preconnect_requires_lights_and_one_is_enabled(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=0)
    alarm = harness.add("8:00", lights="pulse", debrief=False)
    harness.tick(alarm["due"] - harness.clock())
    wait_until(lambda: fake_lights.effect("alarm-" + alarm["id"]) == {"kind": "scene", "scene": "pulse"})
    time.sleep(0.15)
    assert fake_lights.reqs("POST", "/v1/prepare") == []


def test_scheduler_wakes_for_sunrise_start_and_preconnect(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=30)
    alarm = harness.add("8:00", sunrise_minutes=20, lights="pulse", debrief=False)
    now = harness.clock()
    times = harness.service._lights_wake_times_locked(now)
    assert alarm["due"] - 20 * 60 in times
    assert alarm["due"] - 30 in times


def test_fail_open_when_lights_service_is_down(harness, sandbox, write_settings, closed_port_url, monkeypatch):
    (sandbox.home / ".env").write_text("LIGHTS_MCP_TOKEN=sekret-token\n")
    write_settings(lights_url=closed_port_url, lights_preconnect_seconds=0)
    monkeypatch.delenv("LIGHTS_MCP_TOKEN", raising=False)
    alarm = ring_one(harness, "10m", label="pasta", lights="pulse")
    assert [a["id"] for a in harness.ringing()] == [alarm["id"]]
    assert harness.player.sessions[-1] is not None
    wait_until(lambda: harness.service.lights.status.get("error") is not None)
    assert harness.service.lights.status["ok"] is False
    status, state = harness.call("GET", "/api/state")
    assert status == 200 and state["lights"]["ok"] is False and state["lights"]["error"]


def test_fail_open_when_lights_service_is_slow(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights)
    fake_lights.delay = 0.4
    alarm = harness.add("10m", lights="pulse")
    started = time.monotonic()
    with harness.service.lock:
        harness.clock.advance(alarm["due"] - harness.clock())
        harness.service._tick_locked()
    elapsed = time.monotonic() - started
    assert elapsed < 0.2, "ringing must not wait on the lights service"
    assert [a["id"] for a in harness.ringing()] == [alarm["id"]]


def test_no_token_makes_no_requests(harness, sandbox, write_settings, fake_lights, monkeypatch):
    monkeypatch.delenv("LIGHTS_MCP_TOKEN", raising=False)
    write_settings(lights_url=fake_lights.url)
    alarm = ring_one(harness, "10m", lights="pulse")
    harness.call("POST", "/api/lights/test", {"scene": "pulse"})
    time.sleep(0.3)
    assert fake_lights.requests == []
    state = harness.call("GET", "/api/state")[1]
    assert state["lights"]["ok"] is False and "no lights token" in state["lights"]["error"]
    assert [a["id"] for a in harness.ringing()] == [alarm["id"]]


def test_token_comes_from_env_file_then_environ(harness, sandbox, write_settings, fake_lights, monkeypatch):
    configure(sandbox, write_settings, fake_lights, token="file-token")
    monkeypatch.setenv("LIGHTS_MCP_TOKEN", "env-token")
    ring_one(harness, "10m", lights="pulse")
    wait_until(lambda: any(r["auth"] == "Bearer file-token" for r in fake_lights.reqs("PUT")))

    fake_lights2 = FakeLights()
    try:
        fake_lights2.require_token = "env-token"
        (sandbox.home / ".env").write_text("")
        write_settings(lights_url=fake_lights2.url)
        ring_one(harness, "10m", lights="rainbow")
        wait_until(lambda: any(r["auth"] == "Bearer env-token" for r in fake_lights2.reqs("PUT")))
    finally:
        fake_lights2.close()


def test_token_never_appears_in_logs_state_or_api(harness, sandbox, write_settings, fake_lights, caplog, monkeypatch):
    token = "very-secret-lights-token"
    monkeypatch.setenv("LIGHTS_MCP_TOKEN", "wrong-env-token")
    configure(sandbox, write_settings, fake_lights, token=token)
    caplog.set_level("DEBUG")
    alarm = ring_one(harness, "10m", label="pasta", lights="pulse")
    owner = "alarm-" + alarm["id"]
    wait_until(lambda: fake_lights.effect(owner) == {"kind": "scene", "scene": "pulse"})
    assert fake_lights.reqs("PUT")[-1]["auth"] == f"Bearer {token}"
    # A failed call too.
    with fake_lights.lock:
        fake_lights.fail_status = 503
        fake_lights.fail_error = f"bad token {token}"
    harness.call("POST", "/api/lights/test", {"scene": "strobe"})
    wait_until(lambda: "error" in harness.call("GET", "/api/state")[1]["lights"]
               and harness.call("GET", "/api/state")[1]["lights"]["error"] is not None)
    state_text = json.dumps(harness.call("GET", "/api/state")[1])
    settings_text = json.dumps(harness.call("GET", "/api/settings")[1])
    assert token not in caplog.text
    assert token not in state_text and token not in settings_text
    assert token not in json.dumps(harness.call("GET", "/api/state")[1]["lights"])
    for path in sandbox.data.rglob("*"):
        if path.is_file():
            try:
                assert token not in path.read_text()
            except UnicodeDecodeError:
                pass


def test_error_logs_are_rate_limited_to_once_a_minute(closed_port_url, caplog):
    class Clock:
        t = 1000.0

        def __call__(self):
            return self.t

    clk = Clock()
    client = lights_mod.LightsClient(closed_port_url, "tok", clock=clk)
    with caplog.at_level("WARNING", logger="alarm.lights"):
        caplog.clear()
        for _ in range(3):
            assert client.get_effects() is None
        assert len([r for r in caplog.records if "lights:" in r.getMessage()]) == 1
        clk.t += 61
        assert client.get_effects() is None
        assert len([r for r in caplog.records if "lights:" in r.getMessage()]) == 2
    assert client.status == {"ok": False, "error": client.status["error"], "at": clk.t}


def test_timer_rejects_sunrise_over_http(harness):
    status, err = harness.call("POST", "/api/alarms", {"when": "10m", "sunrise_minutes": 20})
    assert status == 400 and "sunrise" in err["error"]
    assert harness.service.book.alarms == {}
    timer = harness.add("10m")
    status, err = harness.call("POST", f"/api/alarms/{timer['id']}", {"sunrise_minutes": 20})
    assert status == 400 and "sunrise" in err["error"]
    assert harness.service.book.alarms[timer["id"]].sunrise_minutes is None


def test_alarm_api_accepts_and_clears_lights_and_sunrise(harness):
    status, body = harness.call("POST", "/api/alarms", {"when": "7:00am", "lights": "pulse",
                                                        "sunrise_minutes": 20})
    assert status == 201
    alarm = body["alarm"]
    assert alarm["lights"] == "pulse" and alarm["sunrise_minutes"] == 20
    changed = harness.call("POST", f"/api/alarms/{alarm['id']}", {"lights": "#00ff00", "sunrise_minutes": 10})[1]["alarm"]
    assert changed["lights"] == "#00ff00" and changed["sunrise_minutes"] == 10
    cleared = harness.call("POST", f"/api/alarms/{alarm['id']}", {"lights": None, "sunrise_minutes": None})[1]["alarm"]
    assert cleared["lights"] is None and cleared["sunrise_minutes"] is None
    no_lights = harness.call("POST", f"/api/alarms/{alarm['id']}", {"lights": "none"})[1]["alarm"]
    assert no_lights["lights"] == "none"


def test_lights_test_endpoint_applies_for_10s_then_restores_baseline(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=0)
    status, body = harness.call("POST", "/api/lights/test", {"scene": "pulse"})
    assert status == 200 and body == {"ok": True, "scene": "pulse", "seconds": 10}
    wait_until(lambda: fake_lights.effect("alarm-test") == {"kind": "scene", "scene": "pulse"})
    harness.tick(5)
    time.sleep(0.1)
    assert fake_lights.effect("alarm-test") is not None
    harness.tick(5)
    wait_until(lambda: fake_lights.effect("alarm-test") is None)
    delete = [r for r in fake_lights.reqs("DELETE") if r["path"] == "/v1/effects/alarm-test"][-1]
    assert delete["query"]["restore"] == "baseline"
    assert harness.call("POST", "/api/lights/test", {"scene": "disco"})[0] == 400
    assert harness.call("POST", "/api/lights/test", {})[0] == 400


def test_preset_cache_refreshes_after_60s(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=0)
    harness.tick(0)
    wait_until(lambda: harness.call("GET", "/api/state")[1]["lights"]["ok"] is True)
    gets = lambda: len(fake_lights.reqs("GET", "/v1/effects"))
    start_gets = gets()
    with fake_lights.lock:
        fake_lights.presets = ["dawn"]
    harness.tick(30)
    time.sleep(0.15)
    assert gets() == start_gets
    harness.tick(31)
    wait_until(lambda: "dawn" in harness.call("GET", "/api/state")[1]["lights"]["scenes"]["presets"])
    assert gets() > start_gets


def test_settings_validation_for_lights(sandbox):
    assert settings_mod.validate({"lights_enabled": "off", "alarm_lights": "Pulse", "timer_lights": "none",
                                  "sunrise_minutes": "15", "lights_after": "preset:dawn",
                                  "lights_preconnect_seconds": "10"}) == {
        "lights_enabled": False, "alarm_lights": "pulse", "timer_lights": "none",
        "sunrise_minutes": 15, "lights_after": "preset:dawn", "lights_preconnect_seconds": 10}
    for key, value in (("lights_url", "http://127.0.0.1:8790"), ("lights_token_env", "LIGHTS_MCP_TOKEN")):
        with pytest.raises(ValueError, match="only be changed on the Pi"):
            settings_mod.validate({key: value}, remote=True)
        settings_mod.save({key: value})
    for bad in ({"lights_url": "ftp://x"}, {"lights_token_env": "BAD NAME"}, {"alarm_lights": "disco"},
                {"lights_after": "sometimes"}, {"sunrise_minutes": 121}, {"lights_preconnect_seconds": -1}):
        with pytest.raises(ValueError):
            settings_mod.validate(bad)
    for key in ("lights_enabled", "alarm_lights", "timer_lights", "sunrise_minutes",
                "lights_after", "lights_preconnect_seconds"):
        settings_mod.validate({key: settings_mod.DEFAULTS[key]}, remote=True)


def test_web_page_has_lights_controls(harness):
    status, body = harness.call("GET", "/")
    assert status == 200
    text = body.decode() if isinstance(body, bytes) else str(body)
    for needle in ("Lights", "Sunrise minutes", "Custom colour", "/api/lights/test",
                   "alarm_lights", "timer_lights", "sunrise_minutes", "lights_after",
                   "lights_preconnect_seconds", "lights_enabled", "lightsstatus"):
        assert needle in text


# --- review regressions -------------------------------------------------------------------------


def test_lights_test_endpoint_refuses_without_token_or_when_off(harness, sandbox, write_settings, fake_lights,
                                                                 monkeypatch):
    monkeypatch.delenv("LIGHTS_MCP_TOKEN", raising=False)
    write_settings(lights_url=fake_lights.url)
    status, body = harness.call("POST", "/api/lights/test", {"scene": "pulse"})
    assert status == 400 and "token" in body["error"]
    configure(sandbox, write_settings, fake_lights, lights_enabled=False)
    status, body = harness.call("POST", "/api/lights/test", {"scene": "pulse"})
    assert status == 400 and "off" in body["error"]


def test_worker_does_not_spin_after_a_token_blip(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=0)
    alarm = ring_one(harness, "10m", lights="pulse")
    owner = "alarm-" + alarm["id"]
    wait_until(lambda: fake_lights.effect(owner) == {"kind": "scene", "scene": "pulse"})
    worker = harness.service.lights
    (sandbox.home / ".env").write_text("")          # .env briefly empty (being rewritten)
    worker.update(dict(worker._desired), dict(worker._restores))
    time.sleep(0.1)
    (sandbox.home / ".env").write_text("LIGHTS_MCP_TOKEN=sekret-token\n")
    worker.update(dict(worker._desired), dict(worker._restores))
    time.sleep(0.1)
    with worker._cond:
        timeout = worker._timeout_locked()
    assert timeout is not None and timeout > 1.0, f"worker would wake every {timeout}s"


def test_prepare_is_retried_after_a_failure(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_preconnect_seconds=30)
    fake_lights.fail_status = 503
    alarm = harness.add("8:00", lights="pulse", debrief=False)
    harness.tick(alarm["due"] - harness.clock() - 30)
    wait_until(lambda: fake_lights.reqs("POST", "/v1/prepare"))
    assert fake_lights.prepares == []
    fake_lights.fail_status = None
    harness.clock.advance(lights_mod.RETRY_SECONDS + 0.1)
    harness.service.lights.update(dict(harness.service.lights._desired))
    wait_until(lambda: fake_lights.prepares == [90])


def test_rejected_restore_preset_falls_back_to_baseline(harness, sandbox, write_settings, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_after="preset:gone", lights_preconnect_seconds=0)
    alarm = ring_one(harness, "10m", lights="pulse")
    owner = "alarm-" + alarm["id"]
    wait_until(lambda: fake_lights.effect(owner) == {"kind": "scene", "scene": "pulse"})
    # The fake rejects the missing preset with 400, like the real service.
    original = fake_lights.server.RequestHandlerClass._handle

    def handle(self, method):
        parsed = urllib.parse.urlparse(self.path)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        if method == "DELETE" and query.get("restore") == "preset:gone":
            with fake_lights.lock:
                fake_lights.requests.append({"method": method, "path": parsed.path, "query": query,
                                             "body": None, "auth": self.headers.get("Authorization")})
            self._send(400, {"error": "unknown preset"})
            return
        original(self, method)
    fake_lights.server.RequestHandlerClass._handle = handle
    harness.call("POST", "/api/dismiss", {"debrief": "none"})
    wait_until(lambda: fake_lights.effect(owner) is None)
    restores = [r["query"].get("restore") for r in fake_lights.reqs("DELETE")]
    assert restores[-2:] == ["preset:gone", "baseline"]


def test_restart_with_lights_off_still_cleans_stale_owners(sandbox, write_settings, clock, fake_player,
                                                           fake_ears, fake_lights):
    configure(sandbox, write_settings, fake_lights, lights_enabled=False)
    with fake_lights.lock:
        fake_lights.effects = {"alarm-old": {"kind": "scene", "scene": "pulse"}}
    service = daemon_mod.AlarmService(clock=clock, player=fake_player, ask=lambda p, c: "x",
                                      say=lambda t, c: None, watch_wake=False, ears=fake_ears)
    try:
        wait_until(lambda: fake_lights.effect("alarm-old") is None)
    finally:
        service.shutdown()


def test_malformed_debrief_prompt_does_not_break_settings(sandbox, write_settings):
    write_settings(debrief_prompt=["x"])
    assert isinstance(settings_mod.load()["debrief_prompt"], str)   # loads instead of raising
