"""Hear "stop" or "snooze" while an alarm rings, with no wake word first.

While something rings, this runs ``parec`` on the echo-cancelled mic (``listen_source``; the
default mic when that device is missing) piped into ``hearstop.py`` under the listener venv. Each
phrase it hears is mapped to ``stop`` or ``snooze`` and handed to ``on_heard``. Nothing listens
when nothing rings, and the processes get the same process-group and parent-death handling as the
player, so a stop or a daemon exit never leaves a mic open.

If the venv, the model or ``parec`` is missing, ``problem()`` says so and nothing starts; the
Hermes wake word, chat, the CLI and the web page still stop alarms.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import settings as settings_mod
from .player import _guard, audio_env, pick_device

log = logging.getLogger("alarm.voicestop")

HEARSTOP = Path(__file__).with_name("hearstop.py")
KWS_MODEL = "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
DEBOUNCE_SECONDS = 3.0


def clean_phrase(text: str) -> str:
    words = re.sub(r"[^a-z' ]+", " ", str(text).lower()).split()
    return " ".join(words[:4])


def phrase_actions(cfg: dict) -> dict[str, str]:
    """``phrase -> "stop" | "snooze"``; a phrase in both lists stops (the safer reading is not)."""
    actions: dict[str, str] = {}
    for key, action in (("snooze_phrases", "snooze"), ("stop_phrases", "stop")):
        for phrase in cfg.get(key) or []:
            if clean_phrase(phrase):
                actions[clean_phrase(phrase)] = action
    return actions


def listen_python(cfg: dict) -> Path:
    return Path(cfg.get("listen_python") or settings_mod.data_dir() / "listen-venv" / "bin" / "python")


def model_dir(cfg: dict) -> Path:
    return Path(cfg.get("kws_model_dir") or settings_mod.data_dir() / "kws" / KWS_MODEL)


class StopListener:
    def __init__(self, settings: Callable[[], dict], on_heard: Callable[..., bool],
                 clock: Callable[[], float] = time.time):
        self.settings = settings
        self.on_heard = on_heard
        self.clock = clock
        self._lock = threading.Lock()
        self._stop: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None
        self._procs: list[subprocess.Popen] = []
        self.listening = False
        self.source = ""
        self.last_error: Optional[str] = None
        self.last_heard: Optional[str] = None

    @staticmethod
    def problem(cfg: dict) -> Optional[str]:
        python, model = listen_python(cfg), model_dir(cfg)
        if not os.access(python, os.X_OK):
            return f"listener venv missing ({python}); run install.sh"
        if not (model / "tokens.txt").exists():
            return f"keyword model missing ({model}); run install.sh"
        if not shutil.which("parec"):
            return "parec is not installed"
        if not phrase_actions(cfg):
            return "no stop or snooze phrases are set"
        return None

    @staticmethod
    def source_problem(cfg: dict, env: dict) -> Optional[str]:
        """Refuse the raw mic when the echo-cancelled one is configured but missing.

        Without echo cancellation the mic hears the alarm itself, so a song lyric could stop it.
        Set ``listen_source`` to "" to listen on the default mic on purpose.
        """
        wanted = cfg.get("listen_source") or ""
        if wanted and not pick_device("sources", wanted, env):
            return f"echo-cancelled mic {wanted} is missing (is rbpi's filter-chain.service running?)"
        return None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and not self._stop.is_set():
                return
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(self._stop,), name="alarm-voicestop", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Close the mic now. Never joins: ``on_heard`` may call this from the listener thread."""
        with self._lock:
            if self._stop is not None:
                self._stop.set()
            procs, self._procs = self._procs, []
        self.listening = False
        _kill(procs, close=False)  # the worker thread closes its pipes when its read ends

    # -- worker ---------------------------------------------------------------------------------

    def _run(self, stop: threading.Event) -> None:
        failures = 0
        while not stop.is_set():
            cfg = self.settings()
            problem = self.problem(cfg)
            if problem:
                if problem != self.last_error:
                    log.warning("not listening for stop: %s", problem)
                self.last_error = problem
                stop.wait(30)
                continue
            source_problem = self.source_problem(cfg, audio_env(cfg))
            if source_problem:
                if source_problem != self.last_error:
                    log.warning("not listening for stop: %s", source_problem)
                self.last_error = source_problem
                stop.wait(10)
                continue
            try:
                ready = self._listen_once(cfg, stop)
            except Exception as exc:  # noqa: BLE001 - the worker must never die while ringing
                log.exception("stop listener failed")
                self.last_error, ready = f"listener error: {exc}", False
            if stop.is_set():
                break
            failures = 0 if ready else failures + 1
            stop.wait(min(30.0, 2.0 * max(1, failures)))
        self.listening = False

    def _listen_once(self, cfg: dict, stop: threading.Event) -> bool:
        env = audio_env(cfg)
        self.source = pick_device("sources", cfg.get("listen_source") or "", env)
        actions = phrase_actions(cfg)
        capture = ["parec", "--raw", "--format=s16le", "--rate=16000", "--channels=1", "--latency-msec=100",
                   "--client-name=clanka-alarm", "--stream-name=alarm stop listener",
                   "--property=media.role=phone"] + ([f"--device={self.source}"] if self.source else [])
        spot = [str(listen_python(cfg)), "-I", str(HEARSTOP), "--model-dir", str(model_dir(cfg)),
                "--threshold", str(cfg.get("voice_stop_threshold", 0.15)),
                "--boost", str(cfg.get("voice_stop_boost", 2.0))]
        for phrase in actions:
            spot += ["--phrase", phrase]
        guard = _guard()
        errlog = tempfile.TemporaryFile()
        procs: list[subprocess.Popen] = []
        ready = False
        began = time.monotonic()
        try:
            first = subprocess.Popen(guard + capture, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=errlog, env=env, process_group=0)
            procs.append(first)
            try:
                second = subprocess.Popen(guard + spot, stdin=first.stdout, stdout=subprocess.PIPE, stderr=errlog,
                                          env=env, process_group=first.pid, text=True)
            finally:
                first.stdout.close()
            procs.append(second)
            with self._lock:
                if stop.is_set():
                    raise _Stopped
                self._procs = procs
            quiet_until = 0.0
            for line in second.stdout:
                if stop.is_set():
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("ready"):
                    ready, self.listening, self.last_error = True, True, None
                    log.info("listening for %s on %s", ", ".join(actions), self.source or "the default mic")
                elif event.get("heard"):
                    phrase = clean_phrase(event["heard"])
                    now = time.monotonic()
                    if phrase in actions and now >= quiet_until:
                        self.last_heard = phrase
                        log.info("heard %r", phrase)
                        # Debounce only a phrase that was acted on; an ignored one must not mute the next.
                        if self.on_heard(actions[phrase], phrase, self.clock()):
                            quiet_until = now + DEBOUNCE_SECONDS
        except _Stopped:
            pass
        except (OSError, ValueError) as exc:
            if not stop.is_set():
                self.last_error = f"stop listener failed: {exc}"
                log.error(self.last_error)
        finally:
            self.listening = False
            with self._lock:
                if self._procs is procs:
                    self._procs = []
            _kill(procs)
            if not stop.is_set() and procs:
                errlog.seek(0, os.SEEK_END)
                errlog.seek(max(0, errlog.tell() - 400))
                detail = errlog.read().decode(errors="replace").strip()
                self.last_error = f"stop listener exited: {detail or 'no output'}"
                log.warning(self.last_error)
            errlog.close()
        # "ready" then an immediate exit (parec died) is a failure, so the retry backs off.
        return ready and time.monotonic() - began > 5


class _Stopped(Exception):
    pass


def _kill(procs: list[subprocess.Popen], close: bool = True) -> None:
    if not procs:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if all(p.poll() is not None for p in procs):
            break
        try:
            os.killpg(procs[0].pid, sig)
        except (ProcessLookupError, PermissionError):
            for p in procs:
                if p.poll() is None:
                    p.send_signal(sig)
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and any(p.poll() is None for p in procs):
            time.sleep(0.02)
    for p in procs:
        try:
            p.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        if close and p.stdout:
            try:
                p.stdout.close()
            except (OSError, ValueError):
                pass
