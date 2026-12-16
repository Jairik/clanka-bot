"""``alarmd``: the one process that owns the alarm book, the clock, the speaker and the web page.

Everything else (Hermes tools, the ``/alarm`` slash command, the ``alarm`` CLI,
the browser) is a client of the loopback HTTP API here, so a chat session ending
or Hermes restarting never touches a pending or ringing alarm. systemd
(``hermes-alarm.service``) is the supervisor; a ``flock`` keeps it to one
instance.

HTTP API (JSON; every non-GET needs ``X-Alarm-Client: 1``):

    GET  /api/health  /api/state  /api/sounds  /api/settings
    POST /api/alarms            {when, label?, repeat?, sound?, debrief?, volume?, ramp?, start_volume?,
                                 lights?, sunrise_minutes?}
    POST /api/alarms/<id>       {enabled?, label?, sound?, debrief?, volume?, ramp?, start_volume?, when?, repeat?,
                                 lights?, sunrise_minutes?, skip_next?, delete?}
    POST /api/dismiss           {ids?, ring_ids?, source?, debrief?: speak|return|none, wait?}
    POST /api/snooze            {ids?, minutes?, source?}
    POST /api/pause             {seconds}
    POST /api/test              {sound?}            play a sound once (not while ringing)
    POST /api/lights/test       {scene}             show a scene for 10 s, then restore baseline
    POST /api/debrief           {speak?}            make a debrief now and return it
    POST /api/sounds            {url, name?, replace?}
    PUT  /api/sounds/upload?name=&filename=&replace=   raw file body
    POST /api/sounds/<name>     {default?: true, delete?: true}
    POST /api/settings          {key: value, ...}
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

from . import __version__, settings as settings_mod, timeparse
from . import lights as lights_mod
from .book import Alarm, AlarmBook, BookError
from .debrief import Debriefs, ask_hermes, build_prompt, speak, speech_recent, stop_speech
from .lights import (LightsWorker, desired_for, owner_for, preconnect_seconds_for, restore_for,
                     ring_scene, sunrise_for, sunrise_start_for)
from .player import Fade, Player, Session, audio_problem
from .sounds import SoundError, SoundLibrary
from .voicestop import StopListener
from .wakewatch import LogWatcher

log = logging.getLogger("alarm")

WEB_DIR = Path(__file__).with_name("web")
MAX_JSON = 64 * 1024


class ApiError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class Settings:
    """``settings.json``, re-read when its mtime changes, so CLI edits apply without a restart."""

    def __init__(self) -> None:
        self._mtime: Optional[tuple] = None
        self._value = settings_mod.load()

    def __call__(self) -> dict[str, Any]:
        try:
            stat = settings_mod.settings_path().stat()
            mtime = (stat.st_mtime_ns, stat.st_size, stat.st_ino)  # os.replace gives each save a new inode
        except OSError:
            mtime = None
        if mtime != self._mtime:
            self._mtime, self._value = mtime, settings_mod.load()
        return self._value


class AlarmService:
    def __init__(self, *, clock: Callable[[], float] = time.time, player: Optional[Player] = None,
                 ask=ask_hermes, say=speak, watch_wake: bool = True, ears=None):
        self.data = settings_mod.data_dir()
        self.settings = Settings()
        cfg = self.settings()
        self.tz = timeparse.local_tz(cfg["timezone"])
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.book = AlarmBook(self.data / "alarms.json", tz=self.tz, settings=self.settings, clock=clock)
        self.sounds = SoundLibrary(self.data, self.settings)
        self.say = say
        self.player = player or Player(self.settings, fallback=lambda: self.sounds.builtin_path("beep"),
                                       speak=lambda text: self.say(text, self.settings()))
        self.debriefs = Debriefs(self.settings, now=self.book.now_dt, ask=ask, say=say)
        self.watch_wake = watch_wake
        wake_log = Path(cfg["wake_log"]).expanduser() if cfg["wake_log"] else settings_mod.hermes_home() / "logs" / "agent.log"
        self.wake = LogWatcher(wake_log, cfg["wake_pattern"], self._on_wake)
        self._live_key = (cfg["timezone"], cfg["wake_log"], cfg["wake_pattern"])
        self.ears = ears if ears is not None else StopListener(self.settings, self._on_heard, clock=self.book.clock)
        self.stopping = threading.Event()
        self.started = time.time()
        self._lights_dismissals: dict[str, dict[str, Any]] = {}
        self._lights_preconnected: set[tuple] = set()
        self.lights = LightsWorker(self.settings, clock=self.book.clock)
        self._sync_lights_locked()

    # -- scheduling -----------------------------------------------------------------------------

    def debrief_key(self, alarm: Alarm) -> str:
        return f"{alarm.id}@{int(alarm.occurrence)}"

    def _prepare_debrief(self, alarm: Alarm) -> None:
        key = self.debrief_key(alarm)
        label, at, alarm_id = alarm.label, max(alarm.occurrence, alarm.due), alarm.id
        cfg = self.settings()

        def prompt() -> str:
            with self.lock:
                others = [("timer" if o.kind == "timer" else "alarm", self.book.now_dt(o.due))
                          for o in self.book.today_others(alarm_id)]
            when = self.book.now_dt(max(at, self.book.clock()))
            return build_prompt(cfg["debrief_prompt"], now=when, label=label, others=others,
                                skill=cfg["debrief_skill"])

        self.debriefs.prepare(key, prompt)

    def _refresh_locked(self) -> None:
        """Apply settings that objects captured at start: the zone and the wake-word watcher."""
        cfg = self.settings()
        key = (cfg["timezone"], cfg["wake_log"], cfg["wake_pattern"])
        if key == self._live_key:
            return
        self._live_key = key
        self.tz = self.book.tz = timeparse.local_tz(cfg["timezone"])
        path = Path(cfg["wake_log"]).expanduser() if cfg["wake_log"] else settings_mod.hermes_home() / "logs" / "agent.log"
        self.wake.stop()
        self.wake = LogWatcher(path, cfg["wake_pattern"], self._on_wake)
        log.info("settings reloaded: zone %s, wake log %s", timeparse.zone_name(self.tz), path)

    # -- lights ----------------------------------------------------------------------------------

    def _record_lights_dismissal_locked(self, alarm: Alarm, event: str) -> None:
        cfg = self.settings()
        self._lights_dismissals[owner_for(alarm)] = {
            "event": event,
            "had_sunrise": sunrise_for(alarm, cfg) > 0,
            "at": self.book.clock(),
        }

    def _clear_lights_dismissal_locked(self, alarm_id: str) -> None:
        self._lights_dismissals.pop(f"alarm-{alarm_id}", None)

    def _sync_lights_locked(self) -> None:
        """Compute the desired effect per alarm and hand it to the lights worker (no HTTP here)."""
        cfg = self.settings()
        now = self.book.clock()
        if not cfg["lights_enabled"]:
            self._lights_preconnected = set()
            self.lights.update({}, {})
            return
        desired: dict[str, dict[str, Any]] = {}
        for alarm in self.book.alarms.values():
            spec = desired_for(alarm, cfg, now)
            if spec is not None:
                owner = owner_for(alarm)
                desired[owner] = spec
                self._lights_dismissals.pop(owner, None)
        # A dismissal only matters until the worker has let go of the effect; keep it a while for a
        # lights service that is down, then forget it (a one-off alarm never comes back).
        live = {owner_for(a) for a in self.book.alarms.values()}
        for owner, rec in list(self._lights_dismissals.items()):
            if owner not in live and now - float(rec.get("at") or now) > 3600:
                self._lights_dismissals.pop(owner, None)
        restores = {owner: restore_for(cfg, bool(rec.get("had_sunrise")))
                    for owner, rec in self._lights_dismissals.items()}
        self.lights.update(desired, restores)
        current_keys = {(a.id, a.occurrence, a.due) for a in self.book.alarms.values()}
        self._lights_preconnected &= current_keys
        pre = int(cfg["lights_preconnect_seconds"] or 0)
        if pre > 0:
            for alarm in self.book.alarms.values():
                seconds = preconnect_seconds_for(alarm, cfg, now)
                if seconds is None:
                    continue
                key = (alarm.id, alarm.occurrence, alarm.due)
                if key not in self._lights_preconnected:
                    self._lights_preconnected.add(key)
                    self.lights.prepare(seconds)

    def _lights_wake_times_locked(self, now: float) -> list[float]:
        cfg = self.settings()
        if not cfg["lights_enabled"]:
            return []
        times: list[float] = []
        pre = int(cfg["lights_preconnect_seconds"] or 0)
        for alarm in self.book.alarms.values():
            if not alarm.enabled:
                continue
            if alarm.state == "pending":
                start = sunrise_start_for(alarm, cfg)
                if start is not None and start > now:
                    times.append(start)
            if alarm.state in ("pending", "snoozed") and pre > 0:
                if ring_scene(alarm, cfg) is None and sunrise_for(alarm, cfg) <= 0:
                    continue
                key = (alarm.id, alarm.occurrence, alarm.due)
                if key in self._lights_preconnected:
                    continue
                instant = alarm.due - pre
                if instant > now:
                    times.append(instant)
        return times

    def _tick_locked(self) -> None:
        self._refresh_locked()
        result = self.book.tick()
        for alarm in result.fired:
            log.info("ringing %s %r", alarm.id, alarm.label)
            self._lights_dismissals.pop(owner_for(alarm), None)
            if alarm.debrief:
                self._prepare_debrief(alarm)
        for alarm in result.missed:
            log.warning("missed %s %r", alarm.id, alarm.label)
            if alarm.state == "ringing":
                self._record_lights_dismissal_locked(alarm, "missed")
            else:
                self._lights_dismissals.pop(owner_for(alarm), None)
        lead = float(self.settings()["debrief_lead_seconds"])
        now = self.book.clock()
        for alarm in self.book.alarms.values():
            if alarm.enabled and alarm.debrief and alarm.state == "pending" and alarm.due - lead <= now:
                key = self.debrief_key(alarm)
                job = self.debriefs.jobs.get(key)
                if job is None:
                    self._prepare_debrief(alarm)
        self._sync_player_locked()
        self._sync_lights_locked()

    def _session_for(self, alarm: Alarm) -> Session:
        cfg = self.settings()
        path = self.sounds.resolve(alarm.sound)
        ramp = alarm.ramp if alarm.ramp is not None else cfg["alarm_ramp_seconds" if alarm.kind == "alarm" else "timer_ramp_seconds"]
        announce = None
        if cfg["announce_label"] and alarm.label:
            label = alarm.label.rstrip(".")
            announce = f"{label} timer is done." if alarm.kind == "timer" and "timer" not in label.lower() else f"{label}."
        volume = alarm.volume or cfg["volume"]
        start = alarm.start_volume if alarm.start_volume is not None else cfg["start_volume"]
        return Session(key=alarm.ring_id or alarm.id, path=path, label=alarm.label, volume=volume,
                       start_volume=min(start, volume), ramp=float(ramp or 0),
                       duration=self.sounds.duration(path), announce=announce)

    def _sync_player_locked(self, fade: bool = False) -> None:
        """Make the player match the book. ``fade``: a stop fades out (``fade_out_*`` settings)."""
        ringing = self.book.ringing()
        if not ringing:
            if self.player.current_key() and not self.player.current_key().startswith("test-"):
                cfg = self.settings()
                self.player.ring(None, Fade(cfg["fade_out_seconds"], cfg["fade_out_volume"] / 100) if fade else None)
                stop_speech()   # a label announcement still talking about an alarm that's gone
            self.wake.stop()
            self.ears.stop()
            return
        first = ringing[0]
        if self.player.current_key() != (first.ring_id or first.id):
            self.player.ring(self._session_for(first))
        if self.watch_wake and self.settings()["wake_pattern"]:
            self.wake.start()
        if self.settings()["voice_stop"]:
            self.ears.start()
        else:
            self.ears.stop()

    def _on_heard(self, action: str, phrase: str, heard_at: Optional[float] = None) -> bool:
        """The stop listener heard a phrase while ringing (its thread, lock not held). True = acted on it."""
        cfg = self.settings()
        if speech_recent():
            # The label announcement plays on the normal speaker, outside the echo canceller, so
            # "Stop the oven." would otherwise stop its own alarm.
            log.info("voice %s (%r) ignored: the Pi was talking", action, phrase)
            return False
        with self.lock:
            heard_at = self.book.clock() if heard_at is None else heard_at
            # Only rings that were already ringing when the phrase was heard: a "stop" that waited on
            # the lock while alarm A was dismissed and B started must not stop B.
            ring_ids = [a.ring_id for a in self.book.ringing() if a.ring_id and (a.rang_at or 0) <= heard_at]
        if not ring_ids:
            return False
        try:
            if action == "snooze":
                done = self.snooze({"source": "voice", "ring_ids": ring_ids})["snoozed"]
                reply = f"Snoozed for {cfg['snooze_minutes']} minutes." if done else ""
            else:
                done = self.dismiss({"source": "voice", "debrief": "speak", "ring_ids": ring_ids})["dismissed"]
                reply = "Alarm off." if done else ""
        except ApiError as exc:
            log.info("voice %s ignored: %s", action, exc)
            return False
        log.info("voice %s (%r): %d alarm(s)", action, phrase, len(done))
        if reply:
            threading.Thread(target=self.say, args=(reply, cfg), daemon=True).start()
        return bool(done)

    def _on_wake(self) -> None:
        with self.lock:
            if self.book.ringing():
                seconds = float(self.settings()["voice_pause_seconds"])
                self.player.pause(seconds)
                log.info("paused %.0fs for the wake word", seconds)

    def wait_for_clock(self, max_wait: float = 180) -> None:
        """Before judging anything "missed", give NTP a chance: the Pi boots with a stale clock."""
        if Path("/run/systemd/timesync/synchronized").exists() or not shutil.which("timedatectl"):
            return
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline and not self.stopping.is_set():
            try:
                out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "-p", "NTP", "--value"],
                                     capture_output=True, text=True, timeout=5, check=False).stdout.split()
            except (OSError, subprocess.TimeoutExpired):
                return
            if not out or out[0] == "yes" or (len(out) > 1 and out[1] == "no"):
                return
            log.info("waiting for the clock to sync before checking alarms")
            self.stopping.wait(5)

    def run_scheduler(self) -> None:
        self.wait_for_clock()
        while not self.stopping.is_set():
            with self.cond:
                try:
                    self._tick_locked()
                except Exception:  # noqa: BLE001 - one bad alarm must never stop the clock
                    log.exception("scheduler tick failed")
                nxt = self.book.next_wakeup()
                lead = float(self.settings()["debrief_lead_seconds"])
                now = self.book.clock()
                pending_debriefs = [a.due - lead for a in self.book.alarms.values()
                                    if a.debrief and a.enabled and a.state == "pending"
                                    and self.debrief_key(a) not in self.debriefs.jobs]
                light_times = self._lights_wake_times_locked(now)
                candidates = [t for t in [nxt, *pending_debriefs, *light_times] if t is not None]
                timeout = 15.0
                if candidates:
                    timeout = min(timeout, max(0.05, min(candidates) - now))
                self.cond.wait(timeout)

    def notify(self) -> None:
        with self.cond:
            self.cond.notify_all()

    # -- commands -------------------------------------------------------------------------------

    def _check_sound(self, sound: Optional[str]) -> Optional[str]:
        if not sound:
            return None
        sound = sound.strip().lower()
        if not self.sounds.exists(sound):
            names = ", ".join(s["name"] for s in self.sounds.listing())
            raise ApiError(f"no sound named {sound!r}; available: {names}")
        return sound

    def add(self, body: dict[str, Any]) -> dict[str, Any]:
        when = str(body.get("when") or body.get("duration") or body.get("at") or "").strip()
        with self.lock:
            self._refresh_locked()
            try:
                schedule = timeparse.parse(when, repeat=body.get("repeat") or None, now=self.book.now_dt(), tz=self.tz,
                                           bare_unit=60 if body.get("bare_minutes") else None)
                alarm = self.book.add(schedule, label=str(body.get("label") or ""), sound=self._check_sound(body.get("sound")),
                                      debrief=body.get("debrief"), volume=body.get("volume"), ramp=body.get("ramp"),
                                      start_volume=body.get("start_volume"), lights=body.get("lights"),
                                      sunrise_minutes=body.get("sunrise_minutes"))
            except (timeparse.ParseError, BookError) as exc:
                raise ApiError(str(exc)) from None
            self._clear_lights_dismissal_locked(alarm.id)
            self._sync_lights_locked()
            self.notify()
            return {"alarm": self.book.describe(alarm)}

    def change(self, ident: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            try:
                if body.get("delete"):
                    alarm = self.book.cancel(ident, source=str(body.get("source") or ""))
                    self._clear_lights_dismissal_locked(alarm.id)
                    self._sync_player_locked()
                    self._sync_lights_locked()
                    self.notify()
                    return {"deleted": self.book.describe(alarm)}
                if body.get("skip_next"):
                    alarm = self.book.skip_next(ident, source=str(body.get("source") or ""))
                    self._clear_lights_dismissal_locked(alarm.id)
                    self._sync_lights_locked()
                    self.notify()
                    return {"alarm": self.book.describe(alarm)}
                schedule = None
                if body.get("when"):
                    repeat = body.get("repeat")
                    if repeat is None:
                        current = self.book.find(ident)
                        if current.days:  # moving a repeating alarm keeps its days
                            repeat = ",".join(timeparse.DAY_NAMES[d][:3] for d in current.days)
                    schedule = timeparse.parse(str(body["when"]), repeat=repeat or None,
                                               now=self.book.now_dt(), tz=self.tz)
                elif body.get("repeat") is not None:
                    current = self.book.find(ident)
                    if not current.wall:
                        raise ApiError("a timer can't repeat; set a clock time with `when`")
                    # Keep the stored 24-hour wall exactly; only the days change.
                    days = timeparse.parse_days(str(body["repeat"]) or "once")
                    now_dt = self.book.now_dt()
                    due = timeparse.next_occurrence(current.wall, days or tuple(range(7)), now_dt)
                    schedule = timeparse.Schedule(due=due, kind="alarm", wall=current.wall, days=days)
                light_updates: dict[str, Any] = {}
                if "lights" in body:
                    raw = body.get("lights")
                    light_updates["lights"] = None if raw is None or raw == "" else raw
                if "sunrise_minutes" in body:
                    raw = body.get("sunrise_minutes")
                    light_updates["sunrise_minutes"] = None if raw is None or raw == "" else raw
                alarm = self.book.update(
                    ident, enabled=body.get("enabled"), label=body.get("label"),
                    sound=self._check_sound(body.get("sound")) if body.get("sound") else (None if body.get("sound") is None else ""),
                    debrief=body.get("debrief"), volume=body.get("volume"), ramp=body.get("ramp"),
                    start_volume=body.get("start_volume"), schedule=schedule, **light_updates)
            except (timeparse.ParseError, BookError) as exc:
                raise ApiError(str(exc)) from None
            if any(key in body for key in ("enabled", "when", "repeat")):
                self._clear_lights_dismissal_locked(alarm.id)
            self._sync_player_locked()
            self._sync_lights_locked()
            self.notify()
            return {"alarm": self.book.describe(alarm)}

    def dismiss(self, body: dict[str, Any]) -> dict[str, Any]:
        mode = str(body.get("debrief") or "speak")
        if mode not in ("speak", "return", "none"):
            raise ApiError("debrief must be speak, return or none")
        wait = max(0.0, min(25.0, float(body.get("wait") or 0)))
        with self.lock:
            try:
                done = self.book.dismiss(body.get("ids") or None, source=str(body.get("source") or ""),
                                         ring_ids=body.get("ring_ids") or None)
            except BookError as exc:
                raise ApiError(str(exc)) from None
            self._sync_player_locked(fade=body.get("source") == "voice")
            for alarm in done:
                self._record_lights_dismissal_locked(alarm, "dismissed")
            self._sync_lights_locked()
            if done:
                stop_speech()  # cut a label announcement that is still talking
            keys = []
            for alarm in done:
                if alarm.debrief:
                    self._prepare_debrief(alarm)
                    keys.append(self.debrief_key(alarm))
            described = [self.book.describe(a) for a in done]
            self.notify()
        text = None
        if keys and mode != "none":
            # One debrief per dismissal, even when several debrief alarms stopped together.
            for extra in keys[1:]:
                job = self.debriefs.jobs.get(extra)
                if job:
                    job.delivered = True
            if mode == "return":
                text = self.debriefs.take(keys[0], wait)
                if text is None:
                    self.debriefs.speak_when_ready(keys[0], delay=4.0)
            else:
                # A short pause lets the alarm's stream close and a spoken "Alarm off" finish first.
                self.debriefs.speak_when_ready(keys[0], delay=2.5)
        elif keys:
            for key in keys:
                job = self.debriefs.jobs.get(key)
                if job:
                    job.delivered = True
        return {"dismissed": described, "debrief": text, "debrief_pending": bool(keys) and text is None and mode != "none"}

    def snooze(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            try:
                done = self.book.snooze(body.get("ids") or None, minutes=body.get("minutes"),
                                        source=str(body.get("source") or ""), ring_ids=body.get("ring_ids") or None)
            except BookError as exc:
                raise ApiError(str(exc)) from None
            self._sync_player_locked(fade=body.get("source") == "voice")
            for alarm in done:
                self._clear_lights_dismissal_locked(alarm.id)
            self._sync_lights_locked()
            if done:
                stop_speech()
            self.notify()
            return {"snoozed": [self.book.describe(a) for a in done]}

    def pause(self, body: dict[str, Any]) -> dict[str, Any]:
        seconds = max(0.0, min(120.0, float(body.get("seconds") or self.settings()["voice_pause_seconds"])))
        with self.lock:
            if not self.book.ringing():
                return {"paused_for": 0}
            return {"paused_for": round(self.player.pause(seconds), 1)}

    def test_sound(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if self.book.ringing():
                raise ApiError("an alarm is ringing; stop it first")
            name = self._check_sound(body.get("sound")) or None
            path = self.sounds.resolve(name)
            cfg = self.settings()
            self.player.ring(Session(key=f"test-{time.time()}", path=path, label="preview",
                                     volume=max(1, min(150, int(body.get("volume") or cfg["volume"]))), loops=1,
                                     duration=self.sounds.duration(path)))
            return {"playing": path.stem}

    def stop_test(self) -> None:
        with self.lock:
            key = self.player.current_key()
            if key and key.startswith("test-"):
                self.player.ring(None)

    def test_lights(self, body: dict[str, Any]) -> dict[str, Any]:
        raw = body.get("scene")
        if raw is None or not str(raw).strip():
            raise ApiError("scene is required")
        if str(raw).strip().lower() == "sunrise-end":
            scene = "sunrise-end"
        else:
            try:
                scene = lights_mod.validate_scene(str(raw))
            except ValueError as exc:
                raise ApiError(str(exc)) from None
            if scene == "none":
                raise ApiError("scene is required")
        if not self.settings()["lights_enabled"]:
            raise ApiError("lights are turned off (lights_enabled)")
        if not self.lights.has_token():
            raise ApiError("no lights token; see the Lights section of the alarm README")
        with self.lock:
            self.lights.test_scene(scene)
        return {"ok": True, "scene": scene, "seconds": int(lights_mod.TEST_SECONDS)}

    def settings_changed(self) -> None:
        with self.lock:
            self._sync_lights_locked()
            self.notify()

    def debrief_now(self, body: dict[str, Any]) -> dict[str, Any]:
        cfg = self.settings()
        with self.lock:
            others = [("timer" if o.kind == "timer" else "alarm", self.book.now_dt(o.due)) for o in self.book.today_others()]
            now = self.book.now_dt()
        key = f"manual@{time.time_ns()}"
        job = self.debriefs.prepare(key, lambda: build_prompt(cfg["debrief_prompt"], now=now, label="", others=others,
                                                                         skill=cfg["debrief_skill"]))
        job.ready.wait(timeout=float(cfg["debrief_timeout_seconds"]) + 5)
        job.delivered = True
        if body.get("speak") and job.text:
            threading.Thread(target=self.say, args=(job.text, cfg), daemon=True).start()
        return {"text": job.text, "source": job.source}

    def state(self) -> dict[str, Any]:
        with self.lock:
            cfg = self.settings()
            ringing = self.book.ringing()
            now_dt = self.book.now_dt()
            light_status = self.lights.status
            return {
                "now": self.book.clock(), "now_text": timeparse.fmt_clock(now_dt), "timezone": timeparse.zone_name(self.tz),
                "ringing": [self.book.describe(a) for a in ringing],
                "alarms": self.book.listing(),
                "history": [dict(h, at_text=timeparse.fmt_due(self.book.now_dt(h.get("at") or 0), now_dt))
                            for h in reversed(self.book.history[-15:])],
                "sounds": self.sounds.listing(),
                "player": {"playing": self.player.playing, "paused_for": round(self.player.paused_for(), 1),
                           "backend": self.player.backend, "sink": self.player.sink, "error": self.player.last_error,
                           "audio_problem": audio_problem(cfg)},
                "wake_watch": self.wake.running,
                "voice_stop": {"enabled": bool(cfg["voice_stop"]), "listening": self.ears.listening,
                               "source": self.ears.source, "heard": self.ears.last_heard,
                               "phrases": list(cfg["stop_phrases"]),
                               "problem": (self.ears.problem(cfg) or self.ears.last_error) if cfg["voice_stop"] else None},
                "default_sound": cfg["default_sound"], "snooze_minutes": cfg["snooze_minutes"],
                "lights": {"enabled": bool(cfg["lights_enabled"]), "ok": bool(light_status.get("ok")),
                           "error": light_status.get("error"), "scenes": self.lights.scenes()},
                "last_debrief": self.debriefs.last, "version": __version__,
            }

    def shutdown(self) -> None:
        self.stopping.set()
        self.notify()
        self.lights.shutdown()
        self.wake.stop()
        self.ears.stop()
        self.player.shutdown()
        stop_speech()


# --- HTTP ---------------------------------------------------------------------------------------


def _manifest() -> bytes:
    return json.dumps({
        "name": "Alarms", "short_name": "Alarms", "start_url": "/", "display": "standalone",
        "background_color": "#101112", "theme_color": "#101112",
        "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
    }).encode()


_UPLOADS = threading.BoundedSemaphore(2)


class Handler(BaseHTTPRequestHandler):
    server_version = "clanka-alarm"
    protocol_version = "HTTP/1.1"
    timeout = 30  # per socket read: an idle or trickling client can't hold a thread forever
    service: AlarmService  # set by make_server()

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s %s", self.address_string(), fmt % args)

    # -- plumbing -------------------------------------------------------------------------------

    def _send(self, status: int, body: bytes, ctype: str, *, cache: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=3600" if cache else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if self.close_connection:
            self.send_header("Connection", "close")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                             "img-src 'self' data:; frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        if status >= 400:
            # The request body may be unread; never let it be parsed as the next request.
            self.close_connection = True
        self._send(status, json.dumps(payload).encode(), "application/json")

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            host = host[1:].split("]", 1)[0]
        else:
            host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        allowed = {"127.0.0.1", "localhost", "::1", *[h.lower() for h in self.service.settings()["allowed_hosts"]]}
        return host in allowed or host.endswith(".ts.net")

    def _write_ok(self) -> bool:
        if self.headers.get("X-Alarm-Client") != "1":
            return False
        origin = self.headers.get("Origin")
        if origin == "null":
            return False   # sandboxed iframes and data: URLs; the page and CLI never send it
        if origin:
            netloc = urllib.parse.urlparse(origin).netloc.lower()
            if netloc != (self.headers.get("Host") or "").lower():
                return False
        return True

    def _body(self, limit: int = MAX_JSON) -> bytes:
        length = self.headers.get("Content-Length")
        if length is None or not length.isdigit():
            raise ApiError("Content-Length required", HTTPStatus.LENGTH_REQUIRED)
        size = int(length)
        if size > limit:
            raise ApiError(f"body larger than {limit // 1024} KiB", HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        return self.rfile.read(size)

    def _json_body(self) -> dict[str, Any]:
        raw = self._body()
        if not raw:
            return {}
        try:
            body = json.loads(raw)
        except ValueError:
            raise ApiError("body is not JSON") from None
        if not isinstance(body, dict):
            raise ApiError("body must be a JSON object")
        return body

    def _dispatch(self, method: str) -> None:
        if not self._host_ok():
            self._json(HTTPStatus.FORBIDDEN, {"error": "unexpected Host header"})
            return
        if method != "GET" and not self._write_ok():
            self._json(HTTPStatus.FORBIDDEN, {"error": "write requests need the X-Alarm-Client header from this origin"})
            return
        parsed = urllib.parse.urlparse(self.path)
        try:
            handler = getattr(self, f"_{method.lower()}")
            handler(parsed.path.rstrip("/") or "/", urllib.parse.parse_qs(parsed.query))
        except ApiError as exc:
            self._json(exc.status, {"error": str(exc)})
        except (BookError, SoundError, timeparse.ParseError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except (TypeError, ValueError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": f"bad request: {exc}"})
        except BrokenPipeError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("request failed: %s %s", method, self.path)
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error; see the alarmd log"})

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    # -- routes ---------------------------------------------------------------------------------

    def _get(self, path: str, query: dict) -> None:
        svc = self.service
        if path in ("/", "/index.html"):
            self._send(HTTPStatus.OK, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/icon.svg":
            self._send(HTTPStatus.OK, (WEB_DIR / "icon.svg").read_bytes(), "image/svg+xml", cache=True)
        elif path in ("/hedvig-sans.woff2", "/hedvig-serif.woff2"):
            self._send(HTTPStatus.OK, (WEB_DIR / path[1:]).read_bytes(), "font/woff2", cache=True)
        elif path == "/manifest.webmanifest":
            self._send(HTTPStatus.OK, _manifest(), "application/manifest+json", cache=True)
        elif path == "/api/health":
            self._json(HTTPStatus.OK, {"ok": True, "version": __version__, "uptime_s": round(time.time() - svc.started)})
        elif path == "/api/state":
            self._json(HTTPStatus.OK, svc.state())
        elif path == "/api/sounds":
            self._json(HTTPStatus.OK, {"sounds": svc.sounds.listing()})
        elif path == "/api/settings":
            self._json(HTTPStatus.OK, {"settings": svc.settings()})
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _post(self, path: str, query: dict) -> None:
        svc = self.service
        body = self._json_body()
        parts = path.strip("/").split("/")
        if path == "/api/alarms":
            self._json(HTTPStatus.CREATED, svc.add(body))
        elif len(parts) == 3 and parts[:2] == ["api", "alarms"]:
            self._json(HTTPStatus.OK, svc.change(urllib.parse.unquote(parts[2]), body))
        elif path == "/api/dismiss":
            self._json(HTTPStatus.OK, svc.dismiss(body))
        elif path == "/api/snooze":
            self._json(HTTPStatus.OK, svc.snooze(body))
        elif path == "/api/pause":
            self._json(HTTPStatus.OK, svc.pause(body))
        elif path == "/api/test":
            if body.get("stop"):
                svc.stop_test()
                self._json(HTTPStatus.OK, {"stopped": True})
            else:
                self._json(HTTPStatus.OK, svc.test_sound(body))
        elif path == "/api/debrief":
            self._json(HTTPStatus.OK, svc.debrief_now(body))
        elif path == "/api/lights/test":
            self._json(HTTPStatus.OK, svc.test_lights(body))
        elif path == "/api/sounds":
            url = str(body.get("url") or "").strip()
            if not url:
                raise ApiError("url is required")
            if not _UPLOADS.acquire(blocking=False):
                raise ApiError("another download is in progress; try again shortly", HTTPStatus.TOO_MANY_REQUESTS)
            try:
                sound = svc.sounds.import_url(url, name=str(body.get("name") or ""), replace=bool(body.get("replace")))
            finally:
                _UPLOADS.release()
            self._json(HTTPStatus.CREATED, {"sound": sound})
        elif len(parts) == 3 and parts[:2] == ["api", "sounds"]:
            name = urllib.parse.unquote(parts[2]).lower()
            if body.get("delete"):
                if svc.settings()["default_sound"] == name:
                    settings_mod.save({"default_sound": "beep"})
                svc.sounds.remove(name)
                self._json(HTTPStatus.OK, {"deleted": name})
            elif body.get("default"):
                if not svc.sounds.exists(name):
                    raise ApiError(f"no sound named {name!r}")
                settings_mod.save({"default_sound": name})
                self._json(HTTPStatus.OK, {"default_sound": name})
            else:
                raise ApiError("pass default: true or delete: true")
        elif path == "/api/settings":
            try:
                saved = settings_mod.save(body, remote=True)
            except ValueError as exc:
                raise ApiError(str(exc)) from None
            svc.settings_changed()
            self._json(HTTPStatus.OK, {"settings": saved})
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _put(self, path: str, query: dict) -> None:
        svc = self.service
        if path != "/api/sounds/upload":
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        if not _UPLOADS.acquire(blocking=False):
            raise ApiError("another upload is in progress; try again shortly", HTTPStatus.TOO_MANY_REQUESTS)
        try:
            data = self._body(int(svc.settings()["max_sound_mb"]) * 1024 * 1024)
            filename = (query.get("filename") or [""])[0]
            name = (query.get("name") or [""])[0] or Path(filename).stem
            replace = (query.get("replace") or ["0"])[0] in ("1", "true", "yes")
            sound = svc.sounds.import_bytes(data, name=name, filename=filename, source="upload", replace=replace)
        finally:
            _UPLOADS.release()
        self._json(HTTPStatus.CREATED, {"sound": sound})

    def _delete(self, path: str, query: dict) -> None:
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[:2] == ["api", "alarms"]:
            self._json(HTTPStatus.OK, self.service.change(urllib.parse.unquote(parts[2]), {"delete": True, "source": "web"}))
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    max_connections = 32

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(self.max_connections)

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)  # over the cap: drop instead of spawning another thread
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def make_server(service: AlarmService, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"service": service})
    return _Server((host, port), handler)


def _take_lock(data: Path):
    handle = open(data / "daemon.lock", "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="alarmd", description="clanka alarm daemon")
    parser.add_argument("--host", help="listen address (default from settings: 127.0.0.1)")
    parser.add_argument("--port", type=int, help="listen port (default from settings: 8792)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    lock = _take_lock(settings_mod.data_dir())
    if lock is None:
        log.error("another alarmd holds %s; exiting", settings_mod.data_dir() / "daemon.lock")
        return 3
    service = AlarmService()
    cfg = service.settings()
    host, port = args.host or cfg["host"], args.port or cfg["port"]
    try:
        server = make_server(service, host, port)
    except OSError as exc:
        log.error("can't listen on %s:%s: %s", host, port, exc)
        service.shutdown()
        return 2
    problem = audio_problem(cfg)
    if problem:
        log.warning("audio check: %s (alarms will retry when they ring)", problem)

    def stop(signum, _frame) -> None:
        log.info("signal %s: shutting down", signum)
        service.shutdown()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    scheduler = threading.Thread(target=service.run_scheduler, name="alarm-scheduler", daemon=True)
    scheduler.start()
    log.info("alarmd %s on http://%s:%s (data %s, zone %s)", __version__, host, port, service.data,
             timeparse.zone_name(service.tz))
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        service.shutdown()
        server.server_close()
        lock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
