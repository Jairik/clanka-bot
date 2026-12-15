"""The alarm book: every timer and alarm, their states, and the transitions between them.

Pure state plus a JSON file. No threads, audio or HTTP live here, so the daemon
serialises every call under one lock and the tests drive it with a fake clock.

States: ``pending`` (waiting for ``due``) -> ``ringing`` -> dismissed (a one-off
leaves the book; a repeating alarm goes back to ``pending`` at its next
occurrence). ``snoozed`` is ``pending`` with a pushed-back ``due``. A ring left
unanswered for ``ring_timeout`` is recorded as ``missed`` and handled like a
dismissal.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import timeparse
from .lights import clean_alarm_lights, ring_scene, sunrise_for
from .settings import atomic_write

HISTORY_LIMIT = 30
MAX_ALARMS = 200
_ID_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_UNSET = object()


def clean_label(label: Optional[str]) -> str:
    """Printable, single-spaced, at most 80 characters (control characters also break argv)."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(label or ""))
    return " ".join(text.split())[:80]


@dataclass
class Alarm:
    id: str
    due: float                          # next fire time, epoch seconds
    kind: str = "timer"                 # "timer" (duration) | "alarm" (wall clock)
    label: str = ""
    wall: Optional[str] = None          # "HH:MM" for clock alarms
    days: Optional[list[int]] = None    # weekdays (Mon=0) for a repeating alarm
    sound: Optional[str] = None         # None = the default sound
    enabled: bool = True
    state: str = "pending"              # pending | snoozed | ringing
    created: float = 0.0
    occurrence: float = 0.0             # scheduled time of the current occurrence (snooze keeps it)
    rang_at: Optional[float] = None
    ring_id: Optional[str] = None       # unique per ring, so a stale dismiss cannot hit a new ring
    snoozes: int = 0
    debrief: bool = False
    volume: Optional[int] = None        # percent; None = setting
    ramp: Optional[int] = None          # seconds; None = setting for the kind
    start_volume: Optional[int] = None  # fade-in start, percent; None = setting
    duration: Optional[float] = None    # a timer's length
    lights: Optional[str] = None        # ring scene; None = setting for the kind, "none" = no lights
    sunrise_minutes: Optional[int] = None  # clock alarms only; None = setting, 0 = no sunrise

    @property
    def repeating(self) -> bool:
        return bool(self.days)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Alarm":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in raw.items() if k in known})


@dataclass
class Event:
    alarm: Alarm
    kind: str            # fired | missed
    at: float


@dataclass
class TickResult:
    fired: list[Alarm] = field(default_factory=list)
    missed: list[Alarm] = field(default_factory=list)
    changed: bool = False


class BookError(ValueError):
    pass



def _bounded(value: Any, low: int, high: int) -> Optional[int]:
    if value is None:
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        raise BookError(f"expected a number from {low} to {high}") from None
    if not low <= number <= high:
        raise BookError(f"expected a number from {low} to {high}")
    return number


def _bounded_sunrise(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        raise BookError("sunrise minutes must be a number from 0 to 120") from None
    if not 0 <= number <= 120:
        raise BookError("sunrise minutes must be between 0 and 120")
    return number


def _clean_lights(value: Any) -> Optional[str]:
    try:
        return clean_alarm_lights(value)
    except ValueError as exc:
        raise BookError(str(exc)) from None


class AlarmBook:
    def __init__(self, path: Path, *, tz, settings: Callable[[], dict[str, Any]],
                 clock: Callable[[], float] = time.time):
        self.path = path
        self.tz = tz
        self.settings = settings
        self.clock = clock
        self.alarms: dict[str, Alarm] = {}
        self.history: list[dict[str, Any]] = []
        self.load()

    # -- persistence ----------------------------------------------------------------------------

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text())
            if not isinstance(raw, dict):
                raise ValueError(f"expected an object, got {type(raw).__name__}")
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            # Keep the unreadable file for inspection instead of overwriting it with an empty book.
            backup = self.path.with_suffix(f".corrupt-{int(self.clock())}")
            try:
                self.path.rename(backup)
            except OSError:
                pass
            self.history.append({"event": "error", "at": self.clock(), "detail": f"unreadable book: {exc}"})
            return
        items = raw.get("alarms")
        for item in items if isinstance(items, list) else []:
            try:
                alarm = Alarm.from_dict(item)
                if not isinstance(alarm.id, str) or not isinstance(alarm.due, (int, float)):
                    raise TypeError("bad id or due")
            except (TypeError, ValueError, AttributeError):
                continue
            self.alarms[alarm.id] = alarm
        history = raw.get("history")
        self.history = [h for h in (history if isinstance(history, list) else [])
                        if isinstance(h, dict)][-HISTORY_LIMIT:]

    def save(self) -> None:
        payload = {
            "version": 1,
            "alarms": [asdict(a) for a in sorted(self.alarms.values(), key=lambda a: a.due)],
            "history": self.history[-HISTORY_LIMIT:],
        }
        atomic_write(self.path, json.dumps(payload, indent=1) + "\n")

    # -- helpers --------------------------------------------------------------------------------

    def now_dt(self, now: Optional[float] = None) -> datetime:
        return datetime.fromtimestamp(self.clock() if now is None else now, self.tz)

    def _new_id(self) -> str:
        while True:
            candidate = "".join(secrets.choice(_ID_ALPHABET) for _ in range(4))
            if candidate not in self.alarms:
                return candidate

    def _record(self, alarm: Alarm, event: str, at: float, source: str = "", **extra: Any) -> None:
        self.history.append({"id": alarm.id, "label": alarm.label, "kind": alarm.kind, "event": event,
                             "at": at, "source": source, **extra})
        del self.history[:-HISTORY_LIMIT]

    def find(self, ident: str) -> Alarm:
        ident = (ident or "").strip().lower()
        if ident in self.alarms:
            return self.alarms[ident]
        matches = [a for a in self.alarms.values() if a.label and a.label.lower() == ident]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise BookError(f"more than one alarm is labelled {ident!r}; use its id")
        raise BookError(f"no alarm or timer {ident!r}")

    def ringing(self) -> list[Alarm]:
        return sorted((a for a in self.alarms.values() if a.state == "ringing"), key=lambda a: a.rang_at or 0)

    def ring_timeout(self) -> float:
        return max(1, int(self.settings()["ring_timeout_minutes"])) * 60.0

    def _reschedule_or_drop(self, alarm: Alarm, now: float) -> None:
        """After a ring ends: a repeating alarm moves to its next occurrence, a one-off leaves."""
        if alarm.repeating and alarm.wall:
            nxt = timeparse.next_occurrence(alarm.wall, tuple(alarm.days or ()), self.now_dt(max(now, alarm.occurrence)))
            alarm.due = alarm.occurrence = nxt.timestamp()
            alarm.state, alarm.rang_at, alarm.ring_id, alarm.snoozes = "pending", None, None, 0
        else:
            self.alarms.pop(alarm.id, None)

    # -- commands -------------------------------------------------------------------------------

    def add(self, schedule: timeparse.Schedule, *, label: str = "", sound: Optional[str] = None,
            debrief: Optional[bool] = None, volume: Optional[int] = None, ramp: Optional[int] = None,
            start_volume: Optional[int] = None, lights: Optional[str] = None,
            sunrise_minutes: Optional[int] = None) -> Alarm:
        label = clean_label(label)
        if len(self.alarms) >= MAX_ALARMS:
            raise BookError(f"there are already {MAX_ALARMS} alarms and timers; delete some first")
        if volume is not None and not 1 <= int(volume) <= 150:
            raise BookError("volume must be 1-150")
        lights = _clean_lights(lights)
        sunrise = _bounded_sunrise(sunrise_minutes)
        if schedule.kind != "alarm":
            if sunrise:
                raise BookError("sunrise is only for clock alarms, not timers")
            sunrise = None
        cfg = self.settings()
        if debrief is None:
            # A debrief "of the day" fits a wake-up alarm, not a 3 pm reminder.
            morning = schedule.kind == "alarm" and 4 <= schedule.due.astimezone(self.tz).hour < 12
            debrief = bool(cfg["debrief_alarms"] and morning) if schedule.kind == "alarm" else bool(cfg["debrief_timers"])
        now = self.clock()
        alarm = Alarm(
            id=self._new_id(), due=schedule.due.timestamp(), kind=schedule.kind, label=label,
            wall=schedule.wall, days=list(schedule.days) if schedule.days else None, sound=sound or None,
            created=now, occurrence=schedule.due.timestamp(), debrief=bool(debrief),
            volume=_bounded(volume, 1, 150), ramp=_bounded(ramp, 0, 600), start_volume=_bounded(start_volume, 0, 150),
            duration=schedule.duration, lights=lights, sunrise_minutes=sunrise,
        )
        self.alarms[alarm.id] = alarm
        self.save()
        return alarm

    def dismiss(self, ids: Optional[Iterable[str]] = None, *, source: str = "",
                ring_ids: Optional[Iterable[str]] = None) -> list[Alarm]:
        """Stop ringing alarms (all of them when ``ids`` is empty). Idempotent: nothing ringing is not an error.

        ``ring_ids`` limits the call to specific rings, so a dismiss that raced a new ring is a no-op.
        """
        now = self.clock()
        targets = self.ringing() if not ids else [self.find(i) for i in ids]
        wanted = set(ring_ids or ())
        done = []
        for alarm in targets:
            if alarm.state != "ringing" or (wanted and alarm.ring_id not in wanted):
                continue
            snapshot = Alarm.from_dict(asdict(alarm))
            self._record(alarm, "dismissed", now, source, rang_for=round(now - (alarm.rang_at or now)))
            self._reschedule_or_drop(alarm, now)
            done.append(snapshot)
        if done:
            self.save()
        return done

    def snooze(self, ids: Optional[Iterable[str]] = None, *, minutes: Optional[float] = None,
               source: str = "", ring_ids: Optional[Iterable[str]] = None) -> list[Alarm]:
        now = self.clock()
        minutes = float(minutes if minutes is not None else self.settings()["snooze_minutes"])
        if not 0 < minutes <= 240:
            raise BookError("snooze for 1 to 240 minutes")
        targets = self.ringing() if not ids else [self.find(i) for i in ids]
        wanted = set(ring_ids or ())
        done = []
        for alarm in targets:
            if alarm.state != "ringing" or (wanted and alarm.ring_id not in wanted):
                continue
            alarm.state, alarm.due, alarm.rang_at, alarm.ring_id = "snoozed", now + minutes * 60, None, None
            alarm.snoozes += 1
            self._record(alarm, "snoozed", now, source, minutes=minutes)
            done.append(alarm)
        if done:
            self.save()
        return done

    def cancel(self, ident: str, *, source: str = "") -> Alarm:
        alarm = self.find(ident)
        self.alarms.pop(alarm.id)
        self._record(alarm, "cancelled", self.clock(), source)
        self.save()
        return alarm

    def skip_next(self, ident: str, *, source: str = "") -> Alarm:
        alarm = self.find(ident)
        if not alarm.repeating:
            raise BookError("only a repeating alarm can skip one day; cancel a one-off instead")
        if alarm.state == "ringing":
            raise BookError("that alarm is ringing; dismiss it instead")
        after = self.now_dt(max(alarm.occurrence, self.clock()))
        nxt = timeparse.next_occurrence(alarm.wall or "00:00", tuple(alarm.days or ()), after)
        alarm.due = alarm.occurrence = nxt.timestamp()
        alarm.state, alarm.snoozes = "pending", 0
        self._record(alarm, "skipped", self.clock(), source)
        self.save()
        return alarm

    def update(self, ident: str, *, enabled: Optional[bool] = None, label: Optional[str] = None,
               sound: Optional[str] = None, debrief: Optional[bool] = None, volume: Optional[int] = None,
               ramp: Optional[int] = None, start_volume: Optional[int] = None,
               schedule: Optional[timeparse.Schedule] = None, lights: Any = _UNSET,
               sunrise_minutes: Any = _UNSET) -> Alarm:
        alarm = self.find(ident)
        before, history_len = asdict(alarm), len(self.history)
        try:
            self._apply_update(alarm, enabled=enabled, label=label, sound=sound, debrief=debrief, volume=volume,
                               ramp=ramp, start_volume=start_volume, schedule=schedule, lights=lights,
                               sunrise_minutes=sunrise_minutes)
        except Exception:
            # All or nothing: a rejected field must not leave the others (or `enabled`) applied.
            self.alarms[alarm.id] = Alarm.from_dict(before)
            del self.history[history_len:]
            raise
        self.save()
        return self.alarms.get(alarm.id, alarm)

    def _apply_update(self, alarm: Alarm, *, enabled, label, sound, debrief, volume, ramp, start_volume,
                      schedule, lights=_UNSET, sunrise_minutes=_UNSET) -> None:
        now = self.clock()
        if label is not None:
            alarm.label = clean_label(label)
        if sound is not None:
            alarm.sound = sound or None
        if debrief is not None:
            alarm.debrief = bool(debrief)
        if volume is not None:
            if not 1 <= int(volume) <= 150:
                raise BookError("volume must be 1-150")
            alarm.volume = int(volume)
        if ramp is not None:
            alarm.ramp = _bounded(ramp, 0, 600)
        if start_volume is not None:
            alarm.start_volume = _bounded(start_volume, 0, 150)
        if lights is not _UNSET:
            alarm.lights = _clean_lights(lights)
        if schedule is not None:
            if alarm.state == "ringing":
                raise BookError("that alarm is ringing; dismiss it before changing its time")
            alarm.kind, alarm.wall = schedule.kind, schedule.wall
            alarm.days = list(schedule.days) if schedule.days else None
            alarm.duration = schedule.duration
            alarm.due = alarm.occurrence = schedule.due.timestamp()
            alarm.state, alarm.snoozes = "pending", 0
        if sunrise_minutes is not _UNSET:
            sunrise = _bounded_sunrise(sunrise_minutes)
            if sunrise and alarm.kind != "alarm":
                raise BookError("sunrise is only for clock alarms, not timers")
            alarm.sunrise_minutes = sunrise if alarm.kind == "alarm" else None
        elif schedule is not None and alarm.kind != "alarm":
            alarm.sunrise_minutes = None
        if enabled is not None and enabled != alarm.enabled:
            alarm.enabled = bool(enabled)
            if not alarm.enabled and alarm.state == "ringing":
                self._record(alarm, "dismissed", now, "disabled")
                alarm.state, alarm.rang_at, alarm.ring_id = "pending", None, None
                if alarm.repeating:
                    self._reschedule_or_drop(alarm, now)
            if alarm.enabled and alarm.due <= now:
                if alarm.repeating and alarm.wall:
                    nxt = timeparse.next_occurrence(alarm.wall, tuple(alarm.days or ()), self.now_dt(now))
                    alarm.due = alarm.occurrence = nxt.timestamp()
                elif alarm.wall:
                    # The stored wall is exact 24-hour time; parse_clock would treat 10:00 as 10 or 22.
                    due = timeparse.next_occurrence(alarm.wall, tuple(range(7)), self.now_dt(now))
                    alarm.due = alarm.occurrence = due.timestamp()
                else:
                    raise BookError("that timer has already run out; start a new one")
                alarm.state = "pending"

    # -- clock ----------------------------------------------------------------------------------

    def tick(self) -> TickResult:
        """Fire what is due and expire unanswered rings. Call often; cheap when idle."""
        now = self.clock()
        timeout = self.ring_timeout()
        result = TickResult()
        for alarm in sorted(self.alarms.values(), key=lambda a: a.due):
            if alarm.state == "ringing":
                if now - (alarm.rang_at or now) >= timeout:
                    snapshot = Alarm.from_dict(asdict(alarm))
                    self._record(alarm, "missed", now, "timeout")
                    self._reschedule_or_drop(alarm, now)
                    result.missed.append(snapshot)
                continue
            if not alarm.enabled or alarm.due > now:
                continue
            if now - alarm.due >= timeout:
                # The daemon was down or the clock jumped: too late to be useful.
                snapshot = Alarm.from_dict(asdict(alarm))
                self._record(alarm, "missed", now, "late", late_by=round(now - alarm.due))
                self._reschedule_or_drop(alarm, now)
                result.missed.append(snapshot)
                continue
            alarm.state, alarm.rang_at = "ringing", now
            alarm.ring_id = f"{alarm.id}-{int(now * 1000):x}"
            self._record(alarm, "rang", now, "")
            result.fired.append(alarm)
        if result.fired or result.missed:
            result.changed = True
            self.save()
        return result

    def next_wakeup(self) -> Optional[float]:
        """When ``tick`` next has work: a due time or a ring timeout."""
        timeout = self.ring_timeout()
        times = [a.due for a in self.alarms.values() if a.enabled and a.state != "ringing"]
        times += [(a.rang_at or 0) + timeout for a in self.alarms.values() if a.state == "ringing"]
        return min(times) if times else None

    # -- views ----------------------------------------------------------------------------------

    def describe(self, alarm: Alarm, now: Optional[float] = None) -> dict[str, Any]:
        now = self.clock() if now is None else now
        due_dt, now_dt = self.now_dt(alarm.due), self.now_dt(now)
        data = asdict(alarm)
        data.update({
            "due_iso": due_dt.isoformat(timespec="seconds"),
            "due_text": timeparse.fmt_due(due_dt, now_dt),
            "remaining_s": max(0, round(alarm.due - now)) if alarm.state != "ringing" else 0,
            "remaining_text": timeparse.fmt_duration(alarm.due - now) if alarm.state != "ringing" else "ringing",
            "repeat_text": timeparse.fmt_days(alarm.days),
            "ringing_for_s": round(now - alarm.rang_at) if alarm.rang_at and alarm.state == "ringing" else None,
            "lights_effective": ring_scene(alarm, self.settings()),
            "sunrise_effective": sunrise_for(alarm, self.settings()),
        })
        return data

    def listing(self) -> list[dict[str, Any]]:
        now = self.clock()
        order = {"ringing": 0, "snoozed": 1, "pending": 2}
        alarms = sorted(self.alarms.values(), key=lambda a: (order.get(a.state, 3), not a.enabled, a.due))
        return [self.describe(a, now) for a in alarms]

    def today_others(self, exclude: str = "") -> list[Alarm]:
        now = self.now_dt()
        return [a for a in sorted(self.alarms.values(), key=lambda a: a.due)
                if a.id != exclude and a.enabled and self.now_dt(a.due).date() == now.date() and a.due > now.timestamp()]
