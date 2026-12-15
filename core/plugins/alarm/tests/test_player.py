"""Player tests run against stub ffmpeg/pacat/paplay scripts; nothing here can make a sound."""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path

import pytest

from alarm_plugin.clanka_alarm import player as pl
from alarm_plugin.clanka_alarm import settings as settings_mod
from alarm_plugin.clanka_alarm.player import Player, Session

# Each stub logs "<name> <pid> <argv...>"; `exec sleep` keeps the pid so the test can watch it die.
LONG_FFMPEG = 'echo "ffmpeg $$ $*" >> "$LOG"\nexec sleep 30'
LONG_PACAT = 'echo "pacat $$ $*" >> "$LOG"\nexec cat >/dev/null'
FAIL = 'echo "{n} $$ $*" >> "$LOG"\nexit 1'
OK = 'echo "{n} $$ $*" >> "$LOG"\nexit 0'


@pytest.fixture
def settings():
    return {**settings_mod.DEFAULTS, "gap_seconds": 0.02, "listen_every_seconds": 10, "listen_gap_seconds": 0,
            "pulse_server": "", "sink": ""}


@pytest.fixture
def audio(sandbox, tmp_path):
    """A fake sound file plus a fallback sound, both just paths (the stubs never read them)."""
    sound = tmp_path / "alarm.wav"
    sound.write_bytes(b"RIFF")
    fallback = tmp_path / "fallback-beep.wav"
    fallback.write_bytes(b"RIFF")
    return sound, fallback


@pytest.fixture
def make_player(settings, audio, request):
    made = []

    def make(speak=None):
        p = Player(lambda: settings, fallback=lambda: audio[1], speak=speak or (lambda text: None))
        made.append(p)
        return p
    yield make
    for p in made:
        p.shutdown()


def wait_for(cond, timeout=5.0, step=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(step)
    return False


def pids(sandbox, name):
    return [int(ln.split()[1]) for ln in sandbox.log_lines(name + " ")]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def session(audio, **kw):
    return Session(**{"key": "ring-1", "path": audio[0], "label": "wake up", **kw})


def long_stubs(sandbox):
    sandbox.stub("ffmpeg", LONG_FFMPEG)
    sandbox.stub("pacat", LONG_PACAT)


# --- pure helpers -------------------------------------------------------------------------------


def test_volume_expression_without_ramp_or_gap(audio):
    assert pl._volume_expr(session(audio, volume=80), 0, 10, 0) == "0.800"


def test_volume_expression_ramp_and_listen_gap(audio):
    s = session(audio, volume=80, start_volume=20, ramp=30)
    assert pl._volume_expr(s, 2.5, 10, 1.5) == "min(0.800,0.200+0.600*(t+2.50)/30.00)*lt(mod(t+2.50,10.00),8.50)"


def test_volume_expression_no_ramp_when_already_at_volume(audio):
    s = session(audio, volume=50, start_volume=50, ramp=30)
    assert pl._volume_expr(s, 0, 10, 2) == "0.500*lt(mod(t+0.00,10.00),8.00)"


@pytest.mark.parametrize("gap, every", [(0, 10), (10, 10), (12, 10)])
def test_no_listen_gap_when_disabled_or_longer_than_the_period(audio, gap, every):
    assert "lt(" not in pl._volume_expr(session(audio, volume=100), 0, every, gap)


@pytest.mark.parametrize("elapsed, expected", [(0, 25), (15, 62), (30, 100), (500, 100), (-5, 25)])
def test_ramp_volume(audio, elapsed, expected):
    assert pl.ramp_volume(session(audio, volume=100, start_volume=25, ramp=30), elapsed) == expected


def test_ramp_volume_without_a_ramp(audio):
    assert pl.ramp_volume(session(audio, volume=90, start_volume=10, ramp=0), 5) == 90


def test_audio_problem_reports_a_missing_socket(settings):
    assert "Pulse socket /nonexistent/pulse is missing" in pl.audio_problem({**settings, "pulse_server": "unix:/nonexistent/pulse"})


def test_audio_problem_none_with_the_stub_binaries(settings, monkeypatch):
    monkeypatch.setattr(pl, "PULSE_SOCKET", "/nonexistent/native")
    assert pl.audio_problem(settings) is None


def test_audio_problem_when_no_player_is_installed(settings, tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr(pl, "PULSE_SOCKET", "/nonexistent/native")
    assert "neither paplay nor ffmpeg+pacat" in pl.audio_problem(settings)


def test_audio_env_prefers_the_setting(settings, monkeypatch):
    monkeypatch.setenv("PULSE_SERVER", "unix:/from/env")
    assert pl.audio_env({**settings, "pulse_server": "unix:/from/setting"})["PULSE_SERVER"] == "unix:/from/setting"
    assert pl.audio_env(settings)["PULSE_SERVER"] == "unix:/from/env"


def test_paplay_backend_command(sandbox, settings, audio, tmp_path, make_player, monkeypatch):
    only_paplay = tmp_path / "only-paplay"
    only_paplay.mkdir()
    shutil.copy(sandbox.bin / "paplay", only_paplay / "paplay")
    monkeypatch.setenv("PATH", str(only_paplay))
    player = make_player()
    cmds, backend = player._commands(session(audio, volume=50, start_volume=50), audio[0], {**settings, "sink": "hdmi"})
    assert backend == "paplay"
    assert cmds == [["paplay", f"--volume={65536 // 2}", "--client-name=clanka-alarm", "--stream-name=wake up",
                     "--property=media.role=alarm", "--device=hdmi", str(audio[0])]]


# --- ring / stop with stub processes ------------------------------------------------------------


def test_ring_runs_ffmpeg_into_pacat_with_the_volume_expression(sandbox, settings, audio, make_player):
    long_stubs(sandbox)
    settings.update(listen_every_seconds=10, listen_gap_seconds=1.5, sink="speakers")
    player = make_player()
    player.ring(session(audio, volume=80, start_volume=20, ramp=30))
    assert wait_for(lambda: sandbox.log_lines("ffmpeg ") and sandbox.log_lines("pacat "))
    ffmpeg, pacat = sandbox.log_lines("ffmpeg ")[0], sandbox.log_lines("pacat ")[0]
    assert f"-i {audio[0]}" in ffmpeg
    assert re.search(r"volume='min\(0\.800,0\.200\+0\.600\*\(t\+[\d.]+\)/30\.00\)\*lt\(mod\(t\+[\d.]+,10\.00\),8\.50\)':eval=frame",
                     ffmpeg), ffmpeg
    assert "-f s16le -" in ffmpeg
    assert "--device=speakers" in pacat and "--stream-name=wake up" in pacat and "--property=media.role=alarm" in pacat
    assert player.backend == "ffmpeg+pacat"
    assert wait_for(lambda: player.playing)
    assert player.current_key() == "ring-1"


def test_no_ramp_or_listen_gap_terms_when_not_configured(sandbox, settings, audio, make_player):
    long_stubs(sandbox)
    settings.update(listen_gap_seconds=0)
    make_player().ring(session(audio, volume=100, start_volume=100, ramp=0))
    assert wait_for(lambda: sandbox.log_lines("ffmpeg "))
    line = sandbox.log_lines("ffmpeg ")[0]
    assert "volume='1.000':eval=frame" in line and "min(" not in line and "lt(" not in line


def test_a_preview_has_no_listen_gap(sandbox, settings, audio, make_player):
    sandbox.stub("ffmpeg", OK.format(n="ffmpeg"))
    sandbox.stub("pacat", OK.format(n="pacat"))
    settings.update(listen_gap_seconds=2)
    make_player().ring(session(audio, key="test-1", loops=1))
    assert wait_for(lambda: sandbox.log_lines("ffmpeg "))
    assert "lt(" not in sandbox.log_lines("ffmpeg ")[0]


def test_ring_none_kills_every_child_process(sandbox, audio, make_player):
    long_stubs(sandbox)
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: pids(sandbox, "ffmpeg") and pids(sandbox, "pacat"))
    started = pids(sandbox, "ffmpeg") + pids(sandbox, "pacat")
    assert all(alive(p) for p in started)
    player.ring(None)
    assert wait_for(lambda: not any(alive(p) for p in started), timeout=5), "stub processes survived ring(None)"
    assert wait_for(lambda: not player.playing)
    assert player.current_key() is None
    time.sleep(0.2)
    assert len(pids(sandbox, "ffmpeg")) == len(set(pids(sandbox, "ffmpeg")))
    assert not any(alive(p) for p in pids(sandbox, "ffmpeg") + pids(sandbox, "pacat"))   # nothing respawned


def test_shutdown_kills_the_children_too(sandbox, audio, make_player):
    long_stubs(sandbox)
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: pids(sandbox, "pacat"))
    started = pids(sandbox, "ffmpeg") + pids(sandbox, "pacat")
    player.shutdown()
    assert not any(alive(p) for p in started)


def test_same_key_does_not_restart_but_a_new_key_does(sandbox, audio, make_player):
    long_stubs(sandbox)
    player = make_player()
    player.ring(session(audio, key="a"))
    assert wait_for(lambda: len(pids(sandbox, "ffmpeg")) == 1)
    first = pids(sandbox, "ffmpeg")[0]
    player.ring(session(audio, key="a"))
    time.sleep(0.4)
    assert pids(sandbox, "ffmpeg") == [first] and alive(first)
    player.ring(session(audio, key="b"))
    assert wait_for(lambda: len(pids(sandbox, "ffmpeg")) == 2)
    assert not alive(first)
    assert player.current_key() == "b"


def test_a_finished_loop_replays_until_stopped(sandbox, audio, make_player):
    sandbox.stub("ffmpeg", OK.format(n="ffmpeg"))
    sandbox.stub("pacat", OK.format(n="pacat"))
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: len(sandbox.log_lines("ffmpeg ")) >= 4)
    player.ring(None)


def test_a_preview_plays_once_and_clears_itself(sandbox, audio, make_player):
    sandbox.stub("ffmpeg", OK.format(n="ffmpeg"))
    sandbox.stub("pacat", OK.format(n="pacat"))
    player = make_player()
    player.ring(session(audio, key="test-9", loops=1))
    assert wait_for(lambda: player.current_key() is None)
    time.sleep(0.2)
    assert len(sandbox.log_lines("ffmpeg ")) == 1


def test_announce_is_spoken_once_after_the_first_loop(sandbox, audio, make_player):
    sandbox.stub("ffmpeg", OK.format(n="ffmpeg"))
    sandbox.stub("pacat", OK.format(n="pacat"))
    spoken = []
    player = make_player(speak=spoken.append)
    player.ring(session(audio, announce="pasta timer is done."))
    assert wait_for(lambda: len(sandbox.log_lines("ffmpeg ")) >= 5)
    player.ring(None)
    assert spoken == ["pasta timer is done."]


# --- pause --------------------------------------------------------------------------------------


def test_pause_without_a_session_is_a_noop(make_player):
    player = make_player()
    assert player.pause(5) == 0.0
    assert player.paused_for() == 0.0


def test_pause_stops_playback_for_the_duration_then_resumes(sandbox, audio, make_player):
    long_stubs(sandbox)
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: pids(sandbox, "ffmpeg") and pids(sandbox, "pacat"))
    first = pids(sandbox, "ffmpeg") + pids(sandbox, "pacat")
    remaining = player.pause(2.5)  # long enough that a slow kill under load still lands inside it
    assert 2.0 < remaining <= 2.5
    assert wait_for(lambda: not any(alive(p) for p in first), timeout=3)
    started = len(pids(sandbox, "ffmpeg"))
    assert 0 < player.paused_for() <= 2.5
    assert not player.playing
    time.sleep(0.4)
    assert len(pids(sandbox, "ffmpeg")) == started, "restarted while paused"
    assert wait_for(lambda: len(pids(sandbox, "ffmpeg")) > started, timeout=4), "did not resume after the pause"
    assert player.paused_for() == 0.0
    assert player.current_key() == "ring-1"


def test_pause_never_shortens_an_existing_pause(sandbox, audio, make_player):
    long_stubs(sandbox)
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: pids(sandbox, "ffmpeg"))
    player.pause(30)
    assert player.pause(1) > 25
    player.ring(None)


def test_a_new_ring_clears_the_pause(sandbox, audio, make_player):
    long_stubs(sandbox)
    player = make_player()
    player.ring(session(audio, key="a"))
    assert wait_for(lambda: pids(sandbox, "ffmpeg"))
    player.pause(30)
    player.ring(session(audio, key="b"))
    assert player.paused_for() == 0.0
    assert wait_for(lambda: len(pids(sandbox, "ffmpeg")) == 2, timeout=4)


# --- failures -----------------------------------------------------------------------------------



def test_three_consecutive_failures_switch_to_the_fallback_sound(sandbox, audio, make_player):
    sandbox.stub("ffmpeg", FAIL.format(n="ffmpeg"))
    sandbox.stub("pacat", FAIL.format(n="pacat"))
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: len(sandbox.log_lines("ffmpeg ")) >= 5, timeout=1)
    player.ring(None)
    inputs = [re.search(r"-i (\S+)", ln).group(1) for ln in sandbox.log_lines("ffmpeg ")]
    assert inputs[:3] == [str(audio[0])] * 3
    assert set(inputs[3:]) == {str(audio[1])}
    assert "ffmpeg+pacat exited" in (player.last_error or "")


def test_a_failed_loop_does_not_kill_the_player_thread(sandbox, audio, make_player):
    sandbox.stub("ffmpeg", FAIL.format(n="ffmpeg"))
    sandbox.stub("pacat", FAIL.format(n="pacat"))
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: len(sandbox.log_lines("ffmpeg ")) >= 2, timeout=1)
    assert player._thread.is_alive()


def test_a_success_resets_the_failure_count(sandbox, audio, make_player):
    counter = sandbox.root / "count"
    counter.write_text("0")
    sandbox.stub("ffmpeg", f'''echo "ffmpeg $$ $*" >> "$LOG"
n=$(cat {counter}); n=$((n+1)); echo $n > {counter}
if [ "$n" -le 2 ]; then exit 1; fi
exit 0''')
    sandbox.stub("pacat", OK.format(n="pacat"))
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: len(sandbox.log_lines("ffmpeg ")) >= 8, timeout=1)
    player.ring(None)
    inputs = {re.search(r"-i (\S+)", ln).group(1) for ln in sandbox.log_lines("ffmpeg ")}
    assert inputs == {str(audio[0])}                  # two failures, then success: never the fallback
    assert player.last_error is None


def test_a_player_that_cannot_start_records_an_error_and_survives(sandbox, audio, make_player, monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("exec format error")
    player = make_player()
    monkeypatch.setattr(pl.subprocess, "Popen", refuse)
    player.ring(session(audio))
    assert wait_for(lambda: player.last_error is not None)
    assert "could not start the player: exec format error" in player.last_error
    assert player._thread.is_alive()
    player.ring(None)
    assert player.current_key() is None
