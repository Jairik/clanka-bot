"""Player tests run against stub ffmpeg/pacat/paplay scripts; nothing here can make a sound."""

from __future__ import annotations

import os
import re
import shutil
import signal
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
    return {**settings_mod.DEFAULTS, "gap_seconds": 0.02, "pulse_server": "", "sink": ""}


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


def test_volume_expression_without_ramp(audio):
    assert pl._volume_expr(session(audio, volume=80), 0) == "0.800"


def test_volume_expression_ramp(audio):
    s = session(audio, volume=80, start_volume=20, ramp=30)
    assert pl._volume_expr(s, 2.5) == "min(0.800,0.200+0.600*(t+2.50)/30.00)"


def test_volume_expression_no_ramp_when_already_at_volume(audio):
    s = session(audio, volume=50, start_volume=50, ramp=30)
    assert pl._volume_expr(s, 0) == "0.500"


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
    shutil.copy(sandbox.bin / "pactl", only_paplay / "pactl")
    monkeypatch.setenv("PATH", str(only_paplay))
    player = make_player()
    cmds, backend = player._commands(session(audio, volume=50, start_volume=50), audio[0], {**settings, "sink": "hdmi"})
    assert backend == "paplay"
    assert cmds == [["paplay", f"--volume={65536 // 2}", "--client-name=clanka-alarm", "--stream-name=wake up",
                     "--property=media.role=alarm", "--device=hdmi", str(audio[0])]]


# --- ring / stop with stub processes ------------------------------------------------------------


def test_ring_runs_ffmpeg_into_pacat_with_the_volume_expression(sandbox, settings, audio, make_player):
    long_stubs(sandbox)
    settings.update(sink="speakers")
    player = make_player()
    player.ring(session(audio, volume=80, start_volume=20, ramp=30))
    assert wait_for(lambda: sandbox.log_lines("ffmpeg ") and sandbox.log_lines("pacat "))
    ffmpeg, pacat = sandbox.log_lines("ffmpeg ")[0], sandbox.log_lines("pacat ")[0]
    assert f"-i {audio[0]}" in ffmpeg
    assert re.search(r"volume='min\(0\.800,0\.200\+0\.600\*\(t\+[\d.]+\)/30\.00\)':eval=frame", ffmpeg), ffmpeg
    assert "-f s16le -" in ffmpeg
    assert "--device=speakers" in pacat and "--stream-name=wake up" in pacat and "--property=media.role=alarm" in pacat
    assert player.backend == "ffmpeg+pacat"
    assert wait_for(lambda: player.playing)
    assert player.current_key() == "ring-1"


def test_no_ramp_term_when_not_configured(sandbox, settings, audio, make_player):
    long_stubs(sandbox)
    make_player().ring(session(audio, volume=100, start_volume=100, ramp=0))
    assert wait_for(lambda: sandbox.log_lines("ffmpeg "))
    line = sandbox.log_lines("ffmpeg ")[0]
    assert "volume='1.000':eval=frame" in line and "min(" not in line and "lt(" not in line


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


def proc_state(pid):
    """The kernel's one-letter state: "T" while stopped by SIGSTOP."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return None


def test_pause_freezes_the_sound_in_place_then_resumes_it(sandbox, audio, make_player):
    long_stubs(sandbox)
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: pids(sandbox, "ffmpeg") and pids(sandbox, "pacat"))
    first = pids(sandbox, "ffmpeg") + pids(sandbox, "pacat")
    remaining = player.pause(1.5)
    assert 1.0 < remaining <= 1.5
    assert wait_for(lambda: all(proc_state(p) == "T" for p in first), timeout=1), "not frozen"
    assert 0 < player.paused_for() <= 1.5
    assert wait_for(lambda: not player.playing, timeout=1)
    assert wait_for(lambda: all(proc_state(p) not in ("T", None) for p in first), timeout=3), "not resumed"
    assert wait_for(lambda: player.playing, timeout=1)
    # Resumed, not restarted: a song carries on from the same spot.
    assert pids(sandbox, "ffmpeg") + pids(sandbox, "pacat") == first
    assert player.paused_for() == 0.0
    assert player.current_key() == "ring-1"
    player.ring(None)


def test_stopping_during_a_pause_kills_the_frozen_sound_without_resuming_it(sandbox, audio, make_player, monkeypatch):
    long_stubs(sandbox)
    sent = []
    real_killpg = pl.os.killpg
    monkeypatch.setattr(pl.os, "killpg", lambda pgid, sig: (sent.append(sig), real_killpg(pgid, sig)))
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: pids(sandbox, "ffmpeg") and pids(sandbox, "pacat"))
    first = pids(sandbox, "ffmpeg") + pids(sandbox, "pacat")
    player.pause(30)
    assert wait_for(lambda: all(proc_state(p) == "T" for p in first), timeout=1)
    player.ring(None)
    assert wait_for(lambda: not any(alive(p) for p in first), timeout=2), "frozen processes survived the stop"
    # SIGCONT (or a SIGTERM that only lands once continued) would play a moment of sound after the stop.
    assert sent == [signal.SIGSTOP, signal.SIGKILL]
    time.sleep(0.2)
    assert len(pids(sandbox, "ffmpeg")) == 1, "restarted after the stop"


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


def test_the_fallback_beep_sticks_for_the_rest_of_the_ring(sandbox, tmp_path, make_player):
    """bad, bad, bad, beep, beep, ... and never back to the broken file within one ring."""
    sandbox.stub("ffmpeg", 'echo "ffmpeg $$ $*" >> "$LOG"\ncase "$*" in *broken*) exit 1;; esac\nexit 0')
    sandbox.stub("pacat", 'cat >/dev/null; exit 0')
    broken, beep = tmp_path / "broken.mp3", tmp_path / "beep.wav"
    broken.write_bytes(b"x")
    beep.write_bytes(b"RIFF")
    player = make_player()
    player.fallback = lambda: beep
    player.ring(Session(key="r", path=broken, label="x"))
    assert wait_for(lambda: len(sandbox.log_lines("ffmpeg ")) >= 8, timeout=8)
    player.ring(None)
    order = ["broken" if "broken" in ln else "beep" for ln in sandbox.log_lines("ffmpeg ")]
    assert order[:3] == ["broken"] * 3 and set(order[3:]) == {"beep"}, order


# --- fade-out -----------------------------------------------------------------------------------

# ffmpeg stub: an endless stream of one loud sample value; pacat stub: copy stdin to a file.
LOUD_FFMPEG = ('echo "ffmpeg $$ $*" >> "$LOG"\n'
               'exec python3 -c "import sys,time\n'
               'chunk = (10000).to_bytes(2, \'little\', signed=True) * 2400\n'
               'while True:\n'
               '    sys.stdout.buffer.write(chunk); sys.stdout.buffer.flush(); time.sleep(0.025)"')


def capture_pacat(sandbox, out):
    # Not `cat`: coreutils cat may hold piped data in the kernel and lose it when killed.
    sandbox.stub("pacat", f'echo "pacat $$ $*" >> "$LOG"\nexec python3 -c "import os\n'
                          f'f = open(\'{out}\', \'wb\', 0)\n'
                          f'while chunk := os.read(0, 65536):\n'
                          f'    f.write(chunk)"')


def samples(path):
    data = path.read_bytes()
    return [int.from_bytes(data[i:i + 2], "little", signed=True) for i in range(0, len(data) - 1, 2)]


def test_gain_ramps_on_the_slider_curve():
    now = [0.0]
    gain = pl.Gain(clock=lambda: now[0])
    assert gain.amplitude() == 1.0
    gain.fade(0.0, 1.0)
    now[0] = 0.5
    assert gain.level() == pytest.approx(0.5) and gain.amplitude() == pytest.approx(0.125)
    now[0] = 2.0
    assert gain.amplitude() == 0.0


def test_gain_fade_to_a_level_and_clamped():
    now = [0.0]
    gain = pl.Gain(clock=lambda: now[0])
    gain.fade(1.7, 1.0)
    assert gain.level() == 1.0
    gain.fade(0.5, 0)
    assert gain.level() == 0.5


def test_scale_interpolates_across_the_chunk():
    loud = (1000).to_bytes(2, "little", signed=True) * 4
    assert pl.scale(loud, 1.0, 1.0) is loud
    out = pl.scale(loud, 1.0, 0.0)
    values = [int.from_bytes(out[i:i + 2], "little", signed=True) for i in range(0, 8, 2)]
    assert values == [1000, 750, 500, 250]
    assert pl.scale(loud + b"\x01", 0.5, 0.5) == (500).to_bytes(2, "little", signed=True) * 4   # odd tail dropped


def test_audio_passes_through_the_pump_untouched(sandbox, audio, make_player, tmp_path):
    out = tmp_path / "played.raw"
    sandbox.stub("ffmpeg", LOUD_FFMPEG)
    capture_pacat(sandbox, out)
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: out.exists() and out.stat().st_size > 20000)
    assert set(samples(out)[:10000]) == {10000}


def test_a_fading_stop_lowers_the_sound_then_kills(sandbox, audio, make_player, tmp_path):
    out = tmp_path / "played.raw"
    sandbox.stub("ffmpeg", LOUD_FFMPEG)
    capture_pacat(sandbox, out)
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: out.exists() and out.stat().st_size > 20000)
    started = pids(sandbox, "ffmpeg") + pids(sandbox, "pacat")
    t0 = time.monotonic()
    player.ring(None, pl.Fade(0.5))
    time.sleep(0.25)
    assert all(alive(p) for p in started), "the fade must keep playing"
    assert wait_for(lambda: not any(alive(p) for p in started), timeout=5)
    assert 0.5 <= time.monotonic() - t0 < 2.0
    got = samples(out)
    assert got[0] == 10000 and min(abs(v) for v in got[-2400:]) < 100   # ends near silence
    assert any(0 < v < 9000 for v in got)                                # with steps in between


def test_a_new_ring_cuts_a_fade_short(sandbox, audio, make_player, tmp_path):
    out = tmp_path / "played.raw"
    sandbox.stub("ffmpeg", LOUD_FFMPEG)
    capture_pacat(sandbox, out)
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: pids(sandbox, "pacat"))
    first = pids(sandbox, "ffmpeg") + pids(sandbox, "pacat")
    player.ring(None, pl.Fade(5))
    time.sleep(0.1)
    player.ring(session(audio, key="ring-2"))
    assert wait_for(lambda: not any(alive(p) for p in first), timeout=2)
    assert wait_for(lambda: player.current_key() == "ring-2" and len(pids(sandbox, "pacat")) == 2)


def test_a_paused_ring_stops_without_a_fade(sandbox, audio, make_player):
    long_stubs(sandbox)
    player = make_player()
    player.ring(session(audio))
    assert wait_for(lambda: pids(sandbox, "pacat"))
    started = pids(sandbox, "ffmpeg") + pids(sandbox, "pacat")
    player.pause(30)
    assert wait_for(lambda: player._frozen)
    player.ring(None, pl.Fade(5))
    assert wait_for(lambda: not any(alive(p) for p in started), timeout=2)
