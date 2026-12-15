"""Regressions for the second-opinion review: each test pins one fixed bug."""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
from datetime import datetime

import pytest

from alarm_plugin.clanka_alarm import debrief as debrief_mod
from alarm_plugin.clanka_alarm import sounds as sounds_mod
from alarm_plugin.clanka_alarm import timeparse as tp
from alarm_plugin.clanka_alarm.book import BookError
from alarm_plugin.clanka_alarm.player import Player, Session

NY = tp.ZoneInfo("America/New_York")


def at(*parts) -> datetime:
    return datetime(*parts, tzinfo=NY)


# --- timers are real elapsed time across DST ---------------------------------------------------


@pytest.mark.parametrize("now", [at(2026, 10, 31, 23, 0), at(2027, 3, 13, 23, 0)])
def test_timer_across_a_dst_change_is_real_elapsed_time(now):
    sched = tp.parse("5h", now=now)
    assert sched.due.timestamp() - now.timestamp() == 5 * 3600


# --- "tonight at 12" is midnight ---------------------------------------------------------------


@pytest.mark.parametrize("text, now, expected", [
    ("tonight at 12", at(2026, 12, 14, 10, 0), at(2026, 12, 15, 0, 0)),
    ("tonight at 12", at(2026, 12, 14, 23, 0), at(2026, 12, 15, 0, 0)),
    ("12 at night", at(2026, 12, 14, 10, 0), at(2026, 12, 15, 0, 0)),
    ("tonight at 9", at(2026, 12, 14, 10, 0), at(2026, 12, 14, 21, 0)),
    ("9 at night", at(2026, 12, 14, 10, 0), at(2026, 12, 14, 21, 0)),
])
def test_night_phrases(text, now, expected):
    assert tp.parse(text, now=now).due == expected


# --- moving a repeating alarm keeps its days -----------------------------------------------------


def test_moving_a_repeating_alarm_keeps_its_repeat_rule(harness):
    alarm = harness.add("6:30am", repeat="weekdays")
    status, body = harness.call("POST", f"/api/alarms/{alarm['id']}", {"when": "6:45am"})
    assert status == 200, body
    assert body["alarm"]["days"] == [0, 1, 2, 3, 4]
    assert body["alarm"]["wall"] == "06:45"


def test_moving_with_repeat_once_makes_it_a_one_off(harness):
    alarm = harness.add("6:30am", repeat="weekdays")
    status, body = harness.call("POST", f"/api/alarms/{alarm['id']}", {"when": "6:45am", "repeat": "once"})
    assert status == 200, body
    assert body["alarm"]["days"] is None


# --- update is all or nothing --------------------------------------------------------------------


def test_failed_enable_of_an_expired_timer_leaves_it_disabled(book, clock):
    timer = book.add(tp.parse("10m", now=book.now_dt()))
    book.update(timer.id, enabled=False)
    clock.advance(11 * 60)
    with pytest.raises(BookError):
        book.update(timer.id, enabled=True)
    assert book.alarms[timer.id].enabled is False
    assert book.tick().fired == []


def test_a_rejected_field_rolls_back_the_others(book):
    alarm = book.add(tp.parse("7:00am", now=book.now_dt()), label="old")
    with pytest.raises(BookError):
        book.update(alarm.id, label="new", volume=999)
    assert book.alarms[alarm.id].label == "old"


# --- labels and the player thread ----------------------------------------------------------------


def test_labels_lose_control_characters(book):
    alarm = book.add(tp.parse("10m", now=book.now_dt()), label="tea\x00\ntime\x7f now")
    assert alarm.label == "tea time now"


def test_player_thread_survives_an_exception_in_a_loop(tmp_path):
    calls = []

    def flaky(self, session, path):
        calls.append(time.monotonic())
        if len(calls) == 1:
            raise RuntimeError("boom")
        time.sleep(0.05)
        return True, False

    player = Player(lambda: {"gap_seconds": 0.01}, fallback=lambda: tmp_path / "beep.wav", speak=lambda t: None)
    player._play_once = flaky.__get__(player)
    player.ring(Session(key="k", path=tmp_path / "x.wav"))
    deadline = time.monotonic() + 5
    while len(calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    player.shutdown()
    assert len(calls) >= 2, "the player thread died on the first exception"
    assert player._thread.is_alive() is False  # shut down cleanly afterwards


# --- downloads don't leak file descriptors -------------------------------------------------------


def test_failed_downloads_do_not_leak_fds(tmp_path, monkeypatch):
    class Refusing:
        def open(self, request, timeout=None):
            raise urllib.error.URLError("refused")

    monkeypatch.setattr(sounds_mod, "_check_host", lambda url, allow_private=False: None)
    monkeypatch.setattr(sounds_mod, "_opener", lambda allow_private: Refusing())
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(25):
        with pytest.raises(sounds_mod.SoundError):
            sounds_mod._download("https://example.invalid/x.mp3", 1024, tmp_path)
    assert len(os.listdir("/proc/self/fd")) <= before
    assert not list(tmp_path.glob(".download-*"))


# --- speech can be cut ---------------------------------------------------------------------------


def test_stop_speech_cuts_a_running_announcement(sandbox):
    sandbox.stub("clanka-say", 'cat >/dev/null; exec sleep 30')
    done = threading.Event()
    thread = threading.Thread(target=lambda: (debrief_mod.speak("hello", {"speak_command": ["clanka-say"]}),
                                              done.set()), daemon=True)
    thread.start()
    deadline = time.monotonic() + 3
    while not debrief_mod._speech and time.monotonic() < deadline:
        time.sleep(0.02)
    assert debrief_mod._speech, "speech process never started"
    debrief_mod.stop_speech()
    assert done.wait(3), "speak() still blocked after stop_speech()"
    assert not debrief_mod._speech


# --- settings that objects captured at start reload ----------------------------------------------


def test_timezone_change_applies_without_a_restart(harness, write_settings):
    write_settings(timezone="America/Los_Angeles")
    alarm = harness.add("7:00am")
    assert alarm["due_iso"].endswith("-08:00")
    assert harness.call("GET", "/api/state")[1]["timezone"] == "America/Los_Angeles"


# --- manual debriefs never share a job ----------------------------------------------------------


def test_two_manual_debriefs_get_separate_jobs(harness):
    harness.call("POST", "/api/debrief", {})
    harness.call("POST", "/api/debrief", {})
    manual = [k for k in harness.service.debriefs.jobs if k.startswith("manual@")]
    assert len(manual) == 2


# --- malformed entries inside a valid book -------------------------------------------------------


@pytest.mark.parametrize("payload", [
    {"alarms": ["x", 5, None], "history": "nope"},
    {"alarms": {"not": "a list"}},
    {"alarms": [{"id": 5, "due": "soon"}]},
])
def test_malformed_entries_are_skipped(tmp_path, make_book, payload):
    path = tmp_path / "alarms.json"
    path.write_text(json.dumps(payload))
    book = make_book(path)
    assert book.alarms == {}
    assert isinstance(book.history, list)


def test_dst_fall_back_never_schedules_in_the_past():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from alarm_plugin.clanka_alarm import timeparse as tp
    ny = ZoneInfo("America/New_York")
    now = datetime(2026, 11, 1, 1, 15, tzinfo=ny, fold=1)   # the second 01:15
    assert tp.parse("1:30am", now=now).due.timestamp() > now.timestamp()
    assert tp.next_occurrence("01:30", tuple(range(7)), now).timestamp() > now.timestamp()


@pytest.mark.parametrize("text", ["midnight tonight", "tonight at midnight", "tonight at 12 am", "12 midnight"])
def test_midnight_tonight(text):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from alarm_plugin.clanka_alarm import timeparse as tp
    now = datetime(2026, 12, 15, 14, 0, tzinfo=ZoneInfo("America/New_York"))
    assert tp.parse(text, now=now).due == datetime(2026, 12, 16, 0, 0, tzinfo=ZoneInfo("America/New_York"))


def test_labels_with_spaces_and_unicode_reach_the_daemon(harness):
    from alarm_plugin.clanka_alarm.client import Client, seg
    harness.add("7am", label="café / wake?")
    client = Client(url=harness.base)
    alarm = client.post("/api/alarms/" + seg("café / wake?"), {"enabled": False})["alarm"]
    assert alarm["label"] == "café / wake?" and alarm["enabled"] is False


def test_repeating_12_at_night_is_midnight():
    from alarm_plugin.clanka_alarm import timeparse as tp
    assert tp.parse_wall("12 at night") == "00:00"
    assert tp.parse_wall("10 at night") == "22:00"
