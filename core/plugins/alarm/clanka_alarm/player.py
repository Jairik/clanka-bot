"""One long-lived player thread that loops the current alarm's sound until told to stop.

Backends, best first:

* ``ffmpeg | pacat``: decodes any format and fades in from ``start_volume`` with
  one filter expression. The samples pass through this process on the way, so a
  stop can fade them out (``Fade``) before the processes are killed.
* ``paplay --volume``: libsndfile formats only; the fade-in steps once per loop and
  a stop is always instant.

A pause (the wake word was heard) freezes the processes with SIGSTOP and resumes
them with SIGCONT, so a song carries on from the same spot instead of restarting.

Each loop's processes get their own process group and, when ``setpriv`` exists,
a parent-death signal, so they never outlive the daemon. Under systemd the unit's
control group is the backstop. A loop that fails three times in a row switches to
the built-in beep, and a loop that runs far past its expected length is killed.
"""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("alarm.player")

PULSE_SOCKET = "/run/clanka-audio/native"
PACAT_LATENCY_S = 0.12   # matches --latency-msec below
# The pipe into pacat holds audio already past the gain. The default 64 KiB is 0.34 s, which would
# delay a fade by that much; 16 KiB (85 ms) plus pacat's buffer still covers a stall in this process.
PUMP_PIPE_BYTES = 16384
PUMP_PIPE_S = PUMP_PIPE_BYTES / 192000


@dataclass
class Session:
    key: str                     # ring id; the same key keeps playing without a restart
    path: Path
    label: str = ""
    volume: int = 100            # percent
    start_volume: int = 100
    ramp: float = 0.0            # seconds from start_volume to volume
    duration: Optional[float] = None
    announce: Optional[str] = None   # spoken once after the first loop
    loops: Optional[int] = None      # None = until stopped (previews use 1)
    started: float = field(default_factory=time.monotonic)


@dataclass(frozen=True)
class Fade:
    """Fade the sound from where it is down to ``to`` (fraction of now) over ``seconds``, then stop."""
    seconds: float
    to: float = 0.0


class Gain:
    """A multiplier the pump applies to every sample: 1.0 until ``fade`` starts a ramp.

    The ramp is linear in "slider" terms and cubed into amplitude, the curve volume sliders use,
    so a fade sounds even instead of hanging loud and dropping at the end.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._from = self._to = 1.0
        self._t0 = 0.0
        self._seconds = 0.0

    def level(self) -> float:
        with self._lock:
            if self._seconds <= 0:
                return self._to
            frac = min(1.0, max(0.0, (self._clock() - self._t0) / self._seconds))
            return self._from + (self._to - self._from) * frac

    def amplitude(self) -> float:
        return self.level() ** 3

    def fade(self, to: float, seconds: float) -> None:
        start = self.level()
        with self._lock:
            self._from, self._to = start, max(0.0, min(1.0, to))
            self._t0, self._seconds = self._clock(), max(0.0, seconds)


PUMP_CHUNK = 4800   # bytes of s16le stereo at 48 kHz: 25 ms


def scale(chunk: bytes, start: float, end: float) -> bytes:
    """``chunk`` (s16le) with its gain moving from ``start`` to ``end`` across it."""
    if start >= 0.9999 and end >= 0.9999:
        return chunk
    samples = array("h")
    samples.frombytes(chunk[: len(chunk) & ~1])
    n = len(samples) or 1
    step = (end - start) / n
    samples = array("h", [int(v * (start + step * i)) for i, v in enumerate(samples)])
    return samples.tobytes()


def pump(src, dst, gain: Gain) -> None:
    """Copy decoded audio from ffmpeg to pacat, applying ``gain``. Ends when either side closes."""
    last = gain.amplitude()
    try:
        while True:
            chunk = src.read(PUMP_CHUNK)
            if not chunk:
                break
            now = gain.amplitude()
            dst.write(scale(chunk, last, now))
            dst.flush()   # a buffered pipe would hold up to 128 KiB (0.7 s), so the fade would land late
            last = now
    except (OSError, ValueError):
        pass   # the player killed a side: normal at every stop
    finally:
        for end in (dst, src):
            try:
                end.close()
            except (OSError, ValueError):
                pass


def audio_env(settings: dict) -> dict[str, str]:
    env = dict(os.environ)
    server = settings.get("pulse_server") or env.get("PULSE_SERVER", "")
    if not server and os.path.exists(PULSE_SOCKET):
        server = f"unix:{PULSE_SOCKET}"
    if server:
        env["PULSE_SERVER"] = server
    return env


def audio_problem(settings: dict) -> Optional[str]:
    """A reason playback can't work, checked before ringing (``None`` = looks fine)."""
    server = audio_env(settings).get("PULSE_SERVER", "")
    if server.startswith("unix:") and not os.path.exists(server[5:]):
        return f"Pulse socket {server[5:]} is missing"
    if not (shutil.which("paplay") or (shutil.which("ffmpeg") and shutil.which("pacat"))):
        return "neither paplay nor ffmpeg+pacat is installed"
    return None


_DEVICES: dict[tuple[str, str], tuple[float, set[str]]] = {}
_DEVICES_LOCK = threading.Lock()


def pulse_devices(kind: str, env: dict[str, str]) -> Optional[set[str]]:
    """Names of the server's ``sinks`` or ``sources``, cached 5 s; ``None`` when pactl can't tell."""
    now = time.monotonic()
    key = (kind, env.get("PULSE_SERVER", ""))
    with _DEVICES_LOCK:
        hit = _DEVICES.get(key)
        if hit and now - hit[0] < 2:
            return hit[1]
    pactl = shutil.which("pactl")
    if not pactl:
        return None
    try:
        out = subprocess.run([pactl, "list", "short", kind], capture_output=True, text=True, timeout=3,
                             env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    names = {cols[1] for cols in (line.split("\t") for line in out.stdout.splitlines()) if len(cols) > 1}
    with _DEVICES_LOCK:
        _DEVICES[key] = (now, names)
    return names


def forget_devices() -> None:
    with _DEVICES_LOCK:
        _DEVICES.clear()


def pick_device(kind: str, wanted: str, env: dict[str, str]) -> str:
    """``wanted`` when the server has it, else "" (the default device).

    The echo-cancel sink and source are virtual: if that filter isn't running, an alarm aimed at
    it would be silent. Falling back to the default device keeps it audible.
    """
    if not wanted:
        return ""
    names = pulse_devices(kind, env)
    if names is not None and wanted in names:
        return wanted
    log.info("%s %r not found; using the default", kind[:-1], wanted)
    return ""


def _guard() -> list[str]:
    setpriv = shutil.which("setpriv")
    return [setpriv, "--pdeathsig", "KILL", "--"] if setpriv else []


def _volume_expr(session: Session, offset: float) -> str:
    v1 = session.volume / 100.0
    if session.ramp > 0 and session.start_volume < session.volume:
        v0 = session.start_volume / 100.0
        return f"min({v1:.3f},{v0:.3f}+{v1 - v0:.3f}*(t+{offset:.2f})/{session.ramp:.2f})"
    return f"{v1:.3f}"


def ramp_volume(session: Session, elapsed: float) -> int:
    if session.ramp <= 0 or session.start_volume >= session.volume:
        return session.volume
    frac = min(1.0, max(0.0, elapsed / session.ramp))
    return int(round(session.start_volume + (session.volume - session.start_volume) * frac))


class Player:
    def __init__(self, settings: Callable[[], dict], fallback: Callable[[], Path],
                 speak: Callable[[str], None]):
        self.settings = settings
        self.fallback = fallback
        self.speak = speak
        self._lock = threading.Lock()
        self._changed = threading.Event()
        self._session: Optional[Session] = None
        self._paused_until = 0.0
        self._procs: list[subprocess.Popen] = []
        self._fade: Optional[Fade] = None     # how the next stop should sound
        self._frozen = False
        self._stopping = False
        self.last_error: Optional[str] = None
        self.playing = False
        self.backend = ""
        self.sink = ""
        self._thread = threading.Thread(target=self._run, name="alarm-player", daemon=True)
        self._thread.start()

    # -- control --------------------------------------------------------------------------------

    def ring(self, session: Optional[Session], fade: Optional[Fade] = None) -> None:
        """Play ``session`` (replacing any other), or stop with ``None``. Same key = no restart.

        ``fade`` applies to a stop (``None``): the sound fades out before the processes go.
        """
        with self._lock:
            current = self._session
            if session is not None and current is not None and current.key == session.key:
                return
            self._session = session
            self._fade = fade if session is None and fade and fade.seconds > 0 else None
            if session is None or (current is not None and current.key != session.key):
                self._paused_until = 0.0
        self._changed.set()

    def pause(self, seconds: float) -> float:
        with self._lock:
            if self._session is None:
                return 0.0
            self._paused_until = max(self._paused_until, time.monotonic() + max(0.0, seconds))
            remaining = self._paused_until - time.monotonic()
        self._changed.set()
        return remaining

    def paused_for(self) -> float:
        with self._lock:
            return max(0.0, self._paused_until - time.monotonic()) if self._session else 0.0

    def current_key(self) -> Optional[str]:
        with self._lock:
            return self._session.key if self._session else None

    def shutdown(self) -> None:
        self._stopping = True
        self.ring(None)
        self._thread.join(timeout=3)
        self._kill()

    # -- loop -----------------------------------------------------------------------------------

    def _wait(self, seconds: float) -> bool:
        """Sleep up to ``seconds``; ``True`` if something changed meanwhile."""
        changed = self._changed.wait(timeout=max(0.0, seconds))
        self._changed.clear()
        return changed

    def _run(self) -> None:
        """The only player thread: an exception in one loop is logged and retried, never fatal."""
        state = {"failures": 0, "announced": None, "loops": {}, "fallback": None}
        while not self._stopping:
            try:
                self._step(state)
            except Exception as exc:  # noqa: BLE001
                log.exception("player loop failed")
                self.last_error = f"player error: {exc}"
                self._kill()
                self._wait(2)

    def _step(self, state: dict) -> None:
        """One pass: idle, wait out a pause, or play the current sound once."""
        with self._lock:
            session, paused = self._session, self._paused_until - time.monotonic()
        if session is None:
            self.playing = False
            state["failures"], state["announced"], state["fallback"] = 0, None, None
            self._wait(3600)
            return
        if paused > 0:
            self.playing = False
            self._wait(paused)
            return
        loops = state["loops"]
        if session.loops is not None and loops.get(session.key, 0) >= session.loops:
            with self._lock:
                if self._session is session:
                    self._session = None
            return
        # Once a sound has failed three times in a row, this ring keeps the built-in beep: one good
        # beep must not send it back to the broken file (three silent loops per beep).
        if state["failures"] >= 3:
            state["fallback"] = session.key
        on_fallback = state.get("fallback") == session.key
        path = self.fallback() if on_fallback else session.path
        ok, interrupted = self._play_once(session, path)
        loops[session.key] = loops.get(session.key, 0) + 1
        if len(loops) > 50:
            state["loops"] = {session.key: loops[session.key]}
        if interrupted:
            return
        if ok:
            state["failures"] = 0
            if not on_fallback:
                self.last_error = None
        else:
            state["failures"] += 1
            forget_devices()   # a vanished echo-cancel sink must not be reused from the cache
            if state["failures"] == 3:
                log.warning("sound %s failed 3 times; switching to the built-in beep", session.path)
            if state["failures"] > 6:
                self._wait(min(10, state["failures"]))  # audio is down; retry with backoff, never spin
                return
        if session.announce and state["announced"] != session.key and self._still_current(session):
            state["announced"] = session.key
            try:
                self.speak(session.announce)
            except Exception as exc:  # noqa: BLE001 - announcing is best effort
                log.info("announce failed: %s", exc)
        self._wait(float(self.settings().get("gap_seconds", 0.8)))

    def _still_current(self, session: Session) -> bool:
        with self._lock:
            return self._session is session and self._paused_until <= time.monotonic() and not self._stopping

    def _commands(self, session: Session, path: Path, cfg: dict) -> tuple[list[list[str]], str]:
        offset = time.monotonic() - session.started
        sink = self.sink = pick_device("sinks", cfg.get("sink") or "", audio_env(cfg))
        name = (session.label or "alarm")[:60]
        if shutil.which("ffmpeg") and shutil.which("pacat"):
            expr = _volume_expr(session, offset)
            decode = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(path),
                      "-af", f"volume='{expr}':eval=frame", "-ac", "2", "-ar", "48000", "-f", "s16le", "-"]
            play = ["pacat", "--playback", "--raw", "--format=s16le", "--rate=48000", "--channels=2",
                    f"--latency-msec={int(PACAT_LATENCY_S * 1000)}", "--client-name=clanka-alarm", f"--stream-name={name}",
                    "--property=media.role=alarm"] + ([f"--device={sink}"] if sink else [])
            return [decode, play], "ffmpeg+pacat"
        volume = ramp_volume(session, offset)
        play = ["paplay", f"--volume={int(65536 * volume / 100)}", "--client-name=clanka-alarm",
                f"--stream-name={name}", "--property=media.role=alarm"] + ([f"--device={sink}"] if sink else [])
        return [play + [str(path)]], "paplay"

    def _play_once(self, session: Session, path: Path) -> tuple[bool, bool]:
        """Play ``path`` once. Returns (succeeded, interrupted_by_a_change)."""
        cfg = self.settings()
        commands, self.backend = self._commands(session, path, cfg)
        env = audio_env(cfg)
        guard = _guard()
        limit = (session.duration or 0) + 15 if session.duration else float(cfg.get("max_sound_minutes", 15)) * 60 + 15
        started = time.monotonic()
        # stderr goes to a file, not a pipe: a chatty child can never block on a full pipe, and the
        # tail is still readable after the process is gone.
        with self._lock:
            # pick_device may have taken a moment; a Stop in that window must not start a new loop.
            if self._session is not session or self._stopping:
                return True, True
        errlog = tempfile.TemporaryFile()
        gain, pumper = Gain(), None
        try:
            first = subprocess.Popen(guard + commands[0], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE if len(commands) > 1 else subprocess.DEVNULL,
                                     stderr=errlog, env=env, process_group=0)
            procs = [first]
            if len(commands) > 1:
                try:
                    second = subprocess.Popen(guard + commands[1], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                              stderr=errlog, env=env, process_group=first.pid)
                except BaseException:
                    first.stdout.close()
                    raise
                procs.append(second)
                try:
                    fcntl.fcntl(second.stdin.fileno(), getattr(fcntl, "F_SETPIPE_SZ", 1031), PUMP_PIPE_BYTES)
                except OSError:
                    pass   # the default size only makes a fade start a little late
                pumper = threading.Thread(target=pump, args=(first.stdout, second.stdin, gain),
                                          name="alarm-pump", daemon=True)
                pumper.start()
        except (OSError, ValueError) as exc:
            if "first" in locals():
                with self._lock:
                    self._procs = [first]
                self._kill()
            errlog.close()
            self.last_error = f"could not start the player: {exc}"
            log.error(self.last_error)
            return False, False
        with self._lock:
            self._procs = procs
        self.playing = True
        interrupted = False
        try:
            while any(p.poll() is None for p in procs):
                if self._changed.wait(timeout=0.1):
                    self._changed.clear()
                    held = self._hold(session, procs)
                    if held is None:
                        interrupted = True
                        if pumper is not None:
                            self._fade_out(gain, procs)
                        break
                    started += held
                    continue
                if time.monotonic() - started > limit:
                    self.last_error = f"player hung on {path.name}; killed"
                    log.warning(self.last_error)
                    break
        finally:
            self._kill()
            if pumper is not None:
                pumper.join(timeout=2)
            self.playing = False
        try:
            if interrupted:
                return True, True
            codes = [p.returncode for p in procs]
            if all(code == 0 for code in codes):
                return True, False
            errlog.seek(0, os.SEEK_END)
            errlog.seek(max(0, errlog.tell() - 400))
            detail = errlog.read().decode(errors="replace").strip()
            self.last_error = f"{self.backend} exited {codes}: {detail or 'no output'}"
            log.warning(self.last_error)
            return False, False
        finally:
            errlog.close()

    def _fade_out(self, gain: Gain, procs: list[subprocess.Popen]) -> None:
        """Run the stop's fade, if it asked for one, before the caller kills ``procs``.

        A new ring or a shutdown cuts the fade short. The extra wait lets the audio still in the
        pipe and pacat's buffer reach the speaker before the kill.
        """
        with self._lock:
            fade, self._fade = self._fade, None
            if fade is None or self._frozen or self._session is not None:
                return
        gain.fade(fade.to, fade.seconds)
        deadline = time.monotonic() + fade.seconds + PACAT_LATENCY_S + PUMP_PIPE_S
        while time.monotonic() < deadline and any(p.poll() is None for p in procs):
            if self._changed.wait(timeout=min(0.05, max(0.0, deadline - time.monotonic()))):
                self._changed.clear()
                with self._lock:
                    if self._session is not None or self._stopping:
                        return

    def _hold(self, session: Session, procs: list[subprocess.Popen]) -> Optional[float]:
        """Freeze ``procs`` in place while ``session`` is paused.

        Returns the seconds spent frozen once the pause is over, or ``None`` when the session
        changed or the player is stopping (the caller kills the processes, still frozen, so not
        a sample plays after a stop).
        """
        began = time.monotonic()
        while True:
            with self._lock:
                if self._session is not session or self._stopping:
                    return None
                wait = self._paused_until - time.monotonic()
                if wait > 0 and not self._frozen:
                    self._signal(procs, signal.SIGSTOP)
                    self._frozen = True
                elif wait <= 0 and self._frozen:
                    self._signal(procs, signal.SIGCONT)
                    self._frozen = False
            self.playing = wait <= 0
            if wait <= 0:
                return time.monotonic() - began
            self._changed.wait(timeout=wait)
            self._changed.clear()

    @staticmethod
    def _signal(procs: list[subprocess.Popen], sig: int) -> None:
        try:
            os.killpg(procs[0].pid, sig)
        except (ProcessLookupError, PermissionError):
            for p in procs:
                if p.poll() is None:
                    p.send_signal(sig)

    def _kill(self) -> None:
        with self._lock:
            procs, self._procs = self._procs, []
            frozen, self._frozen = self._frozen, False
        if not procs:
            return
        group = procs[0].pid
        # A stopped process holds SIGTERM until it is continued, and continuing it would play a
        # moment of sound after the stop. SIGKILL works on a stopped process, so use it alone.
        for sig in (signal.SIGKILL,) if frozen else (signal.SIGTERM, signal.SIGKILL):
            if all(p.poll() is not None for p in procs):
                break
            try:
                os.killpg(group, sig)
            except (ProcessLookupError, PermissionError):
                for p in procs:
                    if p.poll() is None:
                        p.send_signal(sig)
            deadline = time.monotonic() + 0.6
            while time.monotonic() < deadline and any(p.poll() is None for p in procs):
                time.sleep(0.02)
        for p in procs:
            try:
                p.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            if p.stdout:
                p.stdout.close()
