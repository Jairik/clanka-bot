"""The stop listener, with a stub ``parec`` and a stub spotter; no mic is opened and no model runs."""

from __future__ import annotations

import os
import threading
import time

import pytest

from alarm_plugin.clanka_alarm import settings as settings_mod
from alarm_plugin.clanka_alarm import daemon as daemon_mod
from alarm_plugin.clanka_alarm import player as pl
from alarm_plugin.clanka_alarm import voicestop as vs
from alarm_plugin.clanka_alarm.player import Player, Session

SPOTTER = """#!/bin/sh
echo "spot $$ $*" >> "{log}"
echo '{{"ready": true}}'
sleep 0.1
{lines}
exec sleep 30
"""


def wait_for(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def ears_env(sandbox, tmp_path):
    """A model dir, a stub parec, and a stub listener python; returns (cfg, write_spotter)."""
    model = tmp_path / "model"
    model.mkdir()
    (model / "tokens.txt").write_text("x 0\n")
    sandbox.stub("parec", 'echo "parec $$ $*" >> "$LOG"\nexec sleep 30')
    python = tmp_path / "listen-python"

    def write_spotter(*events):
        lines = "\n".join(f"echo '{e}'" for e in events)
        python.write_text(SPOTTER.format(log=sandbox.log, lines=lines))
        python.chmod(0o755)

    write_spotter()
    cfg = {**settings_mod.DEFAULTS, "listen_python": str(python), "kws_model_dir": str(model)}
    return cfg, write_spotter


def make(cfg, heard):
    return vs.StopListener(lambda: cfg, lambda action, phrase, at=None: heard.append((action, phrase)) or True)


def pids(sandbox, name):
    return [int(ln.split()[1]) for ln in sandbox.log_lines(name + " ")]


def test_phrases_are_cleaned_and_stop_wins_a_tie():
    cfg = {"stop_phrases": ["Stop!", "  alarm   OFF ", "snooze"], "snooze_phrases": ["snooze", "Snooze it", "<x>"]}
    assert vs.phrase_actions(cfg) == {"snooze": "stop", "snooze it": "snooze", "x": "snooze", "stop": "stop",
                                      "alarm off": "stop"}
    assert vs.clean_phrase("one two three four five") == "one two three four"


def test_problem_names_what_is_missing(ears_env, tmp_path):
    cfg, _ = ears_env
    assert vs.StopListener.problem(cfg) is None
    assert "venv missing" in vs.StopListener.problem({**cfg, "listen_python": str(tmp_path / "nope")})
    assert "model missing" in vs.StopListener.problem({**cfg, "kws_model_dir": str(tmp_path / "nope")})
    assert "no stop or snooze" in vs.StopListener.problem({**cfg, "stop_phrases": [], "snooze_phrases": ["!!"]})


def test_hears_a_phrase_once_and_closes_the_mic_on_stop(sandbox, ears_env):
    cfg, write_spotter = ears_env
    write_spotter('{"heard": "stop alarm"}', '{"heard": "stop"}', '{"heard": "made up"}')
    heard = []
    ears = make(cfg, heard)
    ears.start()
    assert wait_for(lambda: heard)
    time.sleep(0.2)
    assert heard == [("stop", "stop alarm")], "a second phrase inside the debounce window fired"
    assert ears.listening and ears.last_heard == "stop alarm"
    procs = pids(sandbox, "parec") + pids(sandbox, "spot")
    assert len(procs) == 2 and all(alive(p) for p in procs)
    spot = sandbox.log_lines("spot ")[0]
    assert "--threshold 0.15" in spot and "--boost 2.0" in spot and "--model-dir" in spot
    assert "--phrase stop" in spot and "--phrase snooze" in spot
    ears.stop()
    assert wait_for(lambda: not any(alive(p) for p in procs)), "mic processes survived stop()"
    assert not ears.listening and not ears.running


def test_capture_uses_the_echo_cancelled_source_when_it_exists(sandbox, ears_env):
    cfg, _ = ears_env
    ears = make(cfg, [])
    ears.start()
    assert wait_for(lambda: sandbox.log_lines("parec "))
    assert "--device=clanka_aec_source" in sandbox.log_lines("parec ")[0]
    assert "--rate=16000" in sandbox.log_lines("parec ")[0] and "--channels=1" in sandbox.log_lines("parec ")[0]
    ears.stop()


def test_no_raw_mic_when_the_echo_cancelled_one_is_missing(sandbox, ears_env):
    """Without echo cancellation the mic hears the alarm itself; a lyric could stop it."""
    cfg, _ = ears_env
    ears = make({**cfg, "listen_source": "not_there"}, [])
    ears.start()
    assert wait_for(lambda: ears.last_error and "echo-cancelled mic not_there is missing" in ears.last_error)
    assert not sandbox.log_lines("parec ")
    ears.stop()


def test_listen_source_blank_uses_the_default_mic_on_purpose(sandbox, ears_env):
    cfg, _ = ears_env
    ears = make({**cfg, "listen_source": ""}, [])
    ears.start()
    assert wait_for(lambda: sandbox.log_lines("parec "))
    assert "--device" not in sandbox.log_lines("parec ")[0]
    assert wait_for(lambda: ears.listening) and ears.source == ""
    ears.stop()


def test_an_ignored_phrase_does_not_start_the_debounce(sandbox, ears_env):
    cfg, write_spotter = ears_env
    write_spotter('{"heard": "stop"}', '{"heard": "stop"}')
    calls = []
    ears = vs.StopListener(lambda: cfg, lambda action, phrase, at=None: calls.append(action) and False)
    ears.start()
    assert wait_for(lambda: len(calls) == 2), calls
    ears.stop()


def test_stop_from_inside_on_heard_does_not_deadlock(sandbox, ears_env):
    cfg, write_spotter = ears_env
    write_spotter('{"heard": "snooze"}')
    done = threading.Event()
    box = {}

    def on_heard(action, phrase, at=None):
        box["ears"].stop()   # the daemon dismisses, which stops the listener, on this same thread
        done.set()

    ears = box["ears"] = vs.StopListener(lambda: cfg, on_heard)
    ears.start()
    assert done.wait(5)
    procs = pids(sandbox, "parec") + pids(sandbox, "spot")
    assert wait_for(lambda: not any(alive(p) for p in procs))
    assert wait_for(lambda: ears._thread is not None and not ears._thread.is_alive())
    assert len(pids(sandbox, "spot")) == 1, "restarted after stop()"


def test_a_crashing_spotter_is_restarted_while_ringing(sandbox, ears_env, tmp_path):
    cfg, _ = ears_env
    python = tmp_path / "crash"
    python.write_text(f'#!/bin/sh\necho "spot $$" >> "{sandbox.log}"\necho boom >&2\nexit 3\n')
    python.chmod(0o755)
    ears = make({**cfg, "listen_python": str(python)}, [])
    ears.start()
    assert wait_for(lambda: len(sandbox.log_lines("spot ")) >= 2, timeout=6), "not retried"
    assert "boom" in (ears.last_error or "")
    ears.stop()


def test_no_start_without_the_venv(sandbox, ears_env, tmp_path):
    cfg, _ = ears_env
    ears = make({**cfg, "listen_python": str(tmp_path / "missing")}, [])
    ears.start()
    assert wait_for(lambda: ears.last_error and "venv missing" in ears.last_error)
    assert not sandbox.log_lines("parec ")
    ears.stop()


# --- the player's sink fallback ----------------------------------------------------------------


@pytest.mark.parametrize("sink, device", [("clanka_aec_sink", "--device=clanka_aec_sink"), ("gone", None), ("", None)])
def test_alarm_sink_falls_back_to_the_default_when_missing(sandbox, sink, device, tmp_path):
    cfg = {**settings_mod.DEFAULTS, "sink": sink}
    player = Player(lambda: cfg, fallback=lambda: tmp_path / "beep.wav", speak=lambda text: None)
    try:
        cmds, _ = player._commands(Session(key="k", path=tmp_path / "a.wav"), tmp_path / "a.wav", cfg)
        play = cmds[-1]
        assert (device in play) if device else not any(a.startswith("--device") for a in play)
        assert player.sink == (sink if device else "")
    finally:
        player.shutdown()


def test_alarm_sink_falls_back_when_pactl_fails(sandbox, tmp_path):
    sandbox.stub("pactl", "exit 1")
    cfg = {**settings_mod.DEFAULTS, "sink": "clanka_aec_sink"}
    player = Player(lambda: cfg, fallback=lambda: tmp_path / "beep.wav", speak=lambda text: None)
    try:
        cmds, _ = player._commands(Session(key="k", path=tmp_path / "a.wav"), tmp_path / "a.wav", cfg)
        assert not any(a.startswith("--device") for a in cmds[-1])
    finally:
        player.shutdown()


# --- the daemon ---------------------------------------------------------------------------------


def ring_now(harness):
    harness.add("1m", label="tea")
    harness.tick(61)
    assert harness.service.book.ringing()


def test_listening_follows_ringing(harness, fake_ears):
    ring_now(harness)
    assert fake_ears.listening and fake_ears.starts >= 1
    harness.call("POST", "/api/dismiss", {"debrief": "none"})
    assert not fake_ears.listening


def test_voice_stop_dismisses_and_says_alarm_off(harness, fake_ears):
    ring_now(harness)
    fake_ears.hear("stop", "stop alarm")
    assert not harness.service.book.ringing()
    assert harness.service.book.history[-1]["source"] == "voice"
    assert wait_for(lambda: "Alarm off." in harness.say_calls)


def test_voice_snooze(harness, fake_ears):
    ring_now(harness)
    fake_ears.hear("snooze")
    assert not harness.service.book.ringing()
    assert harness.service.book.history[-1]["event"] == "snoozed"
    assert wait_for(lambda: any(s.startswith("Snoozed for 9 minutes") for s in harness.say_calls))


def test_a_late_phrase_after_the_alarm_stopped_is_ignored(harness, fake_ears):
    ring_now(harness)
    harness.call("POST", "/api/dismiss", {"debrief": "none"})
    fake_ears.hear("stop")
    time.sleep(0.1)
    assert "Alarm off." not in harness.say_calls


def test_voice_stop_off_in_settings(harness, fake_ears, write_settings):
    write_settings(voice_stop=False)
    ring_now(harness)
    assert fake_ears.starts == 0 and not fake_ears.listening


def test_state_reports_the_listener(harness, fake_ears):
    ring_now(harness)
    vs_state = harness.call("GET", "/api/state")[1]["voice_stop"]
    assert vs_state["enabled"] and vs_state["listening"] and vs_state["phrases"] == ["stop", "stop alarm", "alarm off"]


def test_a_phrase_heard_while_the_pi_talks_is_ignored(harness, fake_ears, monkeypatch):
    """The label announcement ("Stop the oven.") reaches the mic outside the echo canceller."""
    from alarm_plugin.clanka_alarm import daemon as daemon_mod
    ring_now(harness)
    monkeypatch.setattr(daemon_mod, "speech_recent", lambda: True)
    fake_ears.hear("stop")
    assert harness.service.book.ringing()
    monkeypatch.setattr(daemon_mod, "speech_recent", lambda: False)
    fake_ears.hear("stop")
    assert not harness.service.book.ringing()


def test_speech_recent_tracks_the_speak_command(sandbox):
    from alarm_plugin.clanka_alarm import debrief as debrief_mod
    sandbox.stub("clanka-say", "cat >/dev/null")
    debrief_mod._speech_ended = 0.0
    assert not debrief_mod.speech_recent()
    debrief_mod.speak("Stop the oven.", {**settings_mod.DEFAULTS})
    assert debrief_mod.speech_recent()
    assert not debrief_mod.speech_recent(grace=0.0)


def test_a_late_stop_does_not_dismiss_an_alarm_that_started_after_it_was_heard(harness, fake_ears):
    ring_now(harness)
    heard_at = harness.clock()
    harness.call("POST", "/api/dismiss", {"debrief": "none"})   # A is stopped some other way
    harness.add("1m", label="eggs")
    harness.tick(61)                                            # B starts ringing
    assert harness.service._on_heard("stop", "stop", heard_at) is False
    assert [a.label for a in harness.service.book.ringing()] == ["eggs"]


def test_snooze_honours_ring_ids(harness):
    ring_now(harness)
    assert harness.call("POST", "/api/snooze", {"ring_ids": ["nope"]})[1]["snoozed"] == []
    assert harness.service.book.ringing()


def test_a_voice_stop_fades_out(harness, fake_ears, write_settings, monkeypatch):
    monkeypatch.setattr(daemon_mod, "speech_recent", lambda: False)   # an earlier test's speech
    write_settings(fade_out_seconds=1.5, fade_out_volume=10)
    ring_now(harness)
    fake_ears.hear("stop")
    assert wait_for(lambda: harness.player.fades[-1] == pl.Fade(1.5, 0.1))
    assert harness.player.sessions[-1] is None


def test_a_button_stop_is_instant(harness):
    ring_now(harness)
    harness.call("POST", "/api/dismiss", {"debrief": "none"})
    assert harness.player.sessions[-1] is None and harness.player.fades[-1] is None


def test_a_voice_snooze_fades_out(harness, fake_ears, monkeypatch):
    monkeypatch.setattr(daemon_mod, "speech_recent", lambda: False)
    ring_now(harness)
    fake_ears.hear("snooze")
    assert wait_for(lambda: harness.player.fades[-1] == pl.Fade(1.0, 0.0))
