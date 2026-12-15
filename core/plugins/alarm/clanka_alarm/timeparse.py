"""Turn "10m", "in an hour and a half", "7:30am", "tomorrow at 6:45" and "weekdays" into times.

Rules worth knowing:

* A duration needs a unit ("10m", "90 seconds", "half an hour"). A bare number is
  only a duration where the caller says so (``bare_unit``), as ``alarm timer 10`` does.
* A clock time with am/pm, a leading zero ("07:30") or an hour of 0 or 13-23 is
  exact. A bare 1-12 hour ("7:30") means whichever of 07:30 / 19:30 comes next,
  so "7:30" typed at 23:00 is the morning and at 14:00 is the evening.
* Local wall times are built in the configured IANA zone. A time that does not
  exist on a spring-forward day moves forward by the gap (02:30 -> 03:30); a
  repeated fall-back time uses its first occurrence.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_DURATION = 30 * 86400

DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DAY_SHORT = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_DAY_ALIASES = {
    "mon": 0, "monday": 0, "tue": 1, "tues": 1, "tuesday": 1, "wed": 2, "weds": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5, "sun": 6, "sunday": 6,
}
_DAY_WORD = r"(?:mon|tues?|wed(?:s|nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?s?"

_ONES = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
         "eighty": 80, "ninety": 90}

_UNITS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
}
_UNIT_RE = "|".join(sorted(_UNITS, key=len, reverse=True))


class ParseError(ValueError):
    """The text is not a time, duration or repeat rule this module understands."""


@dataclass(frozen=True)
class Schedule:
    due: datetime                  # aware, in the local zone
    kind: str                      # "timer" (duration) or "alarm" (wall clock)
    wall: Optional[str] = None     # "HH:MM" for clock times
    days: Optional[tuple[int, ...]] = None  # weekdays (Mon=0) for a repeating alarm
    duration: Optional[float] = None


# --- zone ---------------------------------------------------------------------------------------


def local_tz(name: str = "") -> tzinfo:
    """The configured IANA zone, else the system's, else UTC."""
    candidates = [name, os.environ.get("TZ", "").lstrip(":")]
    try:
        candidates.append(Path("/etc/timezone").read_text().strip())
    except OSError:
        pass
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            candidates.append(target.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    for key in candidates:
        if key:
            try:
                return ZoneInfo(key)
            except (ZoneInfoNotFoundError, ValueError, OSError):
                continue
    try:
        with open("/etc/localtime", "rb") as handle:
            return ZoneInfo.from_file(handle, key="localtime")
    except (OSError, ValueError):
        return timezone.utc


def zone_name(tz: tzinfo) -> str:
    return getattr(tz, "key", None) or str(tz)


def at_local(day: date, hour: int, minute: int, tz: tzinfo) -> datetime:
    """``day hour:minute`` in ``tz``; a nonexistent DST-gap time moves forward by the gap."""
    naive = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
    return naive.astimezone(timezone.utc).astimezone(tz)


def now_local(tz: tzinfo) -> datetime:
    return datetime.now(tz)


# --- normalising --------------------------------------------------------------------------------


def _normalize(text: str) -> str:
    text = (text or "").strip().lower()
    text = text.replace("’", "'")
    text = re.sub(r"\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)-(?=[a-z])", r"\1 ", text)
    text = re.sub(r"[!?;]+$|\.$", "", text).strip()
    return re.sub(r"\s+", " ", text)


def _words_to_numbers(text: str) -> str:
    tokens = text.split(" ")
    out: list[str] = []
    i = 0
    while i < len(tokens):
        word = tokens[i]
        if word in _TENS:
            value = _TENS[word]
            if i + 1 < len(tokens) and tokens[i + 1] in _ONES and 0 < _ONES[tokens[i + 1]] < 10:
                value += _ONES[tokens[i + 1]]
                i += 1
            out.append(str(value))
        elif word in _ONES:
            out.append(str(_ONES[word]))
        else:
            out.append(word)
        i += 1
    return " ".join(out)


# --- durations ----------------------------------------------------------------------------------


def parse_duration(text: str, *, bare_unit: Optional[float] = None) -> Optional[float]:
    """Seconds for a duration phrase, or ``None`` if ``text`` is not one."""
    t = _normalize(text)
    t = re.sub(r"^(?:set )?(?:an? timer |timer )?(?:for |in |after )?", "", t).strip()
    t = re.sub(r"\b(?:from now|later)$", "", t).strip()
    if not t:
        return None
    iso = re.fullmatch(r"p(?:(\d+)d)?(?:t(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?)?", t)
    if iso and any(iso.groups()):
        d, h, m, s = iso.groups()
        return _check_duration(int(d or 0) * 86400 + int(h or 0) * 3600 + int(m or 0) * 60 + float(s or 0))
    t = _words_to_numbers(t)
    t = re.sub(r"\ba quarter (?:of an? )?(hour)\b", r"0.25 \1", t)
    t = re.sub(r"\bhalf (?:an? )?(hour|minute)\b", r"0.5 \1", t)
    t = re.sub(r"\b(?:a|an)\s+(?=(?:" + _UNIT_RE + r")\b)", "1 ", t)
    t = re.sub(r"(\d+(?:\.\d+)?) and a half (" + _UNIT_RE + r")\b",
               lambda m: f"{float(m.group(1)) + 0.5:g} {m.group(2)}", t)
    t = re.sub(r"(\d+(?:\.\d+)?) (" + _UNIT_RE + r") and a half\b",
               lambda m: f"{float(m.group(1)) + 0.5:g} {m.group(2)}", t)
    if bare_unit and re.fullmatch(r"\d+(?:\.\d+)?", t):
        return _check_duration(float(t) * bare_unit)
    # h:mm:ss / m:ss only when written as a timer length with a unit word is ambiguous; not supported.
    pattern = re.compile(r"(\d+(?:\.\d+)?)\s*(" + _UNIT_RE + r")(?![a-z])")
    pos, total, matched = 0, 0.0, False
    for match in pattern.finditer(t):
        gap = t[pos:match.start()]
        if gap.strip(" ,") not in ("", "and"):
            return None
        total += float(match.group(1)) * _UNITS[match.group(2)]
        pos, matched = match.end(), True
    if not matched or t[pos:].strip(" ,") != "":
        return None
    return _check_duration(total)


def _check_duration(seconds: float) -> float:
    if seconds <= 0:
        raise ParseError("a timer needs a length above zero")
    if seconds > MAX_DURATION:
        raise ParseError("timers can run for at most 30 days")
    return float(seconds)


# --- clock times --------------------------------------------------------------------------------


_TIME_RE = re.compile(
    r"^(?P<h>\d{1,2})(?:(?:[:.h]| )(?P<m>\d{2}))?\s*(?P<mer>a\.?m\.?|p\.?m\.?|am|pm|a|p)?$"
)


def _parse_time_of_day(t: str) -> tuple[list[tuple[int, int]], bool]:
    """Candidate (hour, minute) pairs for a time phrase and whether the hour was explicit."""
    t = t.strip()
    t = re.sub(r"\s*o'?clock\b", "", t).strip()
    if t in ("noon", "midday", "12 noon"):
        return [(12, 0)], True
    if t in ("midnight", "12 midnight"):
        return [(0, 0)], True
    words = _words_to_numbers(t)
    rel = re.fullmatch(r"(half|quarter) (past|to) (\d{1,2})(?: (am|pm))?", words)
    if rel:
        kind, direction, hour, mer = rel.groups()
        hour = int(hour)
        minute = 30 if kind == "half" else (15 if direction == "past" else 45)
        if direction == "to":
            hour = (hour - 1) % 12 or 12
        t = f"{hour}:{minute:02d}{' ' + mer if mer else ''}"
    else:
        # "seven thirty" -> "7 30"; "seven" -> "7"
        t = words
    compact = re.fullmatch(r"(\d{3,4})(?:\s*(am|pm))?", t)
    if compact:
        digits, mer = compact.groups()
        t = f"{digits[:-2]}:{digits[-2:]}{' ' + mer if mer else ''}"
        if len(digits) == 4 and digits[0] == "0":
            t = digits[:2] + ":" + digits[2:] + (" " + mer if mer else "")
    match = _TIME_RE.match(t)
    if not match:
        raise ParseError(f"not a time of day: {t!r}")
    raw_hour, minute = match.group("h"), int(match.group("m") or 0)
    hour = int(raw_hour)
    mer = (match.group("mer") or "").replace(".", "")
    if minute > 59 or hour > 23:
        raise ParseError(f"not a valid time: {t!r}")
    if mer:
        if not 1 <= hour <= 12:
            raise ParseError(f"{t!r}: am/pm needs an hour from 1 to 12")
        base = hour % 12
        return [(base + (12 if mer.startswith("p") else 0), minute)], True
    if hour == 0 or hour >= 13 or (len(raw_hour) == 2 and raw_hour.startswith("0")):
        return [(hour, minute)], True
    return [(hour % 12, minute), (hour % 12 + 12, minute)], False


def _split_day(t: str, now: datetime) -> tuple[str, Optional[date], Optional[str]]:
    """Strip a day selector and part-of-day hint; returns (rest, day, meridiem_hint)."""
    hint = None
    for pattern, value in ((r"\b(?:in the )?morning\b", "am"),
                           (r"\b(?:in the )?(?:afternoon|evening)\b", "pm"),
                           (r"\bat night\b", "night")):
        if re.search(pattern, t):
            hint = value
            t = re.sub(pattern, " ", t)
    day: Optional[date] = None
    iso = re.search(r"\b(\d{4})-(\d{2})-(\d{2})(?:t|\s|$)", t)
    if iso:
        try:
            day = date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError as exc:
            raise ParseError(str(exc)) from None
        t = t[:iso.start()] + " " + t[iso.end():]
    elif re.search(r"\btomorrow\b", t):
        day = now.date() + timedelta(days=1)
        t = re.sub(r"\btomorrow\b", " ", t)
    elif re.search(r"\btonight\b", t):
        day, hint = now.date(), hint or "night"
        t = re.sub(r"\btonight\b", " ", t)
    elif re.search(r"\btoday\b", t):
        day = now.date()
        t = re.sub(r"\btoday\b", " ", t)
    else:
        named = re.search(r"\b(?:on |next |this )?(" + _DAY_WORD + r")\b", t)
        if named:
            weekday = _day_index(named.group(1))
            if weekday is not None:
                ahead = (weekday - now.weekday()) % 7
                day = now.date() + timedelta(days=ahead)  # today if it is that weekday; see below
                t = t[:named.start()] + " " + t[named.end():]
    t = re.sub(r"^(?:set )?(?:an? )?(?:alarm )?(?:for |at |@ ?)?", "", t.strip())
    t = re.sub(r"\b(?:at|for|on)\b", " ", t)
    return re.sub(r"\s+", " ", t).strip(), day, hint


def parse_clock(text: str, now: datetime) -> tuple[datetime, str]:
    """The next ``datetime`` (in ``now``'s zone) a clock phrase names, and its "HH:MM"."""
    tz = now.tzinfo
    assert tz is not None, "now must be timezone-aware"
    t = _normalize(text)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[t ]\d{1,2}:\d{2}(?::\d{2})?", t):
        parsed = datetime.fromisoformat(t.replace(" ", "T")).replace(tzinfo=tz)
        parsed = parsed.astimezone(timezone.utc).astimezone(tz)
        if parsed.timestamp() <= now.timestamp():
            raise ParseError(f"{text!r} is in the past")
        return parsed, parsed.strftime("%H:%M")
    rest, day, hint = _split_day(t, now)
    if not rest:
        raise ParseError(f"no time of day in {text!r}")
    candidates, explicit = _parse_time_of_day(rest)
    night_midnight = False
    if explicit and hint == "night" and candidates and all(h == 0 for h, _ in candidates):
        night_midnight = True   # "midnight tonight", "tonight at 12 am": the coming midnight
    elif not explicit and hint == "night":
        # Evening hours, except that "12 at night" / "tonight at 12" is the coming midnight.
        night_midnight = any(h == 0 for h, _ in candidates)
        candidates = ([(h, m) for h, m in candidates if h == 0] if night_midnight
                      else [(h, m) for h, m in candidates if h >= 12])
    elif not explicit and hint:
        candidates = [(h, m) for h, m in candidates if (h >= 12) == (hint == "pm")]
    if night_midnight and day is not None:
        day = day + timedelta(days=1)
    options: list[datetime] = []
    named_weekday = day is not None and not re.search(r"\b(today|tomorrow|tonight|\d{4}-)", t)
    for hour, minute in candidates:
        if day is not None:
            when = at_local(day, hour, minute, tz)
            if when.timestamp() <= now.timestamp() and named_weekday:
                when = at_local(day + timedelta(days=7), hour, minute, tz)
            if when.timestamp() > now.timestamp():
                options.append(when)
        else:
            when = at_local(now.date(), hour, minute, tz)
            if when.timestamp() <= now.timestamp():
                when = at_local(now.date() + timedelta(days=1), hour, minute, tz)
            options.append(when)
    if not options:
        raise ParseError(f"{text!r} has already passed")
    best = min(options, key=lambda d: d.timestamp())
    return best, f"{best.hour:02d}:{best.minute:02d}"


def parse_wall(text: str) -> str:
    """An exact "HH:MM" for a repeating alarm. Ambiguous 1-12 hours mean the morning."""
    t = _normalize(text)
    t = re.sub(r"^(?:set )?(?:an? )?(?:alarm )?(?:for |at |@ ?)?", "", t).strip()
    hint = None
    for pattern, value in ((r"\b(?:in the )?morning\b", "am"), (r"\b(?:in the )?(?:afternoon|evening)\b", "pm"),
                           (r"\bat night\b", "night")):
        if re.search(pattern, t):
            hint, t = value, re.sub(pattern, " ", t).strip()
    candidates, explicit = _parse_time_of_day(t)
    if not explicit and hint == "night":
        # "12 at night" is midnight, as it is for a one-off alarm; other hours mean the evening.
        candidates = [c for c in candidates if c[0] == 0] or [c for c in candidates if c[0] >= 12] or candidates[:1]
    elif not explicit:
        candidates = [c for c in candidates if (c[0] >= 12) == (hint == "pm")] or candidates[:1]
    hour, minute = candidates[0]
    return f"{hour:02d}:{minute:02d}"


# --- repeat rules -------------------------------------------------------------------------------


def _day_index(word: str) -> Optional[int]:
    word = word.lower().rstrip(".")
    if word.endswith("s") and word[:-1] in _DAY_ALIASES:
        word = word[:-1]
    if word in _DAY_ALIASES:
        return _DAY_ALIASES[word]
    for alias, index in _DAY_ALIASES.items():
        if len(word) >= 3 and alias.startswith(word):
            return index
    return None


def parse_days(text: Optional[str]) -> Optional[tuple[int, ...]]:
    """Weekdays (Mon=0) for a repeat rule, or ``None`` for a one-off."""
    if text is None:
        return None
    t = _normalize(text)
    t = re.sub(r"^(?:repeat(?:ing)?|every|each|on)\s+", "", t)
    t = re.sub(r"^(?:every|each|on)\s+", "", t)
    if t in ("", "once", "none", "never", "no", "off", "one time", "one-off"):
        return None
    if t in ("daily", "day", "everyday", "every day", "all week", "all days", "7 days"):
        return tuple(range(7))
    if t in ("weekday", "weekdays", "week day", "week days", "workday", "workdays", "work days", "work day",
             "mon-fri", "monday-friday", "monday to friday", "monday through friday"):
        return (0, 1, 2, 3, 4)
    if t in ("weekend", "weekends", "week end", "week ends", "sat-sun", "saturday and sunday"):
        return (5, 6)
    spaced = re.fullmatch(r"([a-z]+) (?:to|through|thru) ([a-z]+)", t)
    if spaced:
        return parse_days(f"{spaced.group(1)}-{spaced.group(2)}")
    days: set[int] = set()
    for part in re.split(r"\s*(?:,|/|&|\band\b|\+)\s*|\s+", t):
        if not part or part in ("every", "each", "on"):
            continue
        rng = re.fullmatch(r"([a-z]+)\s*(?:-|to|through|thru)\s*([a-z]+)", part)
        if rng:
            a, b = _day_index(rng.group(1)), _day_index(rng.group(2))
            if a is None or b is None:
                raise ParseError(f"unknown day in {text!r}")
            i = a
            while True:
                days.add(i)
                if i == b:
                    break
                i = (i + 1) % 7
            continue
        index = _day_index(part)
        if index is None:
            raise ParseError(f"unknown repeat rule {text!r}: use daily, weekdays, weekends or day names")
        days.add(index)
    if not days:
        raise ParseError(f"unknown repeat rule {text!r}")
    return tuple(sorted(days))


_REPEAT_SPAN = re.compile(
    r"(?:\b(?:repeat(?:ing)?|every|each)\s+)?(?:\bon\s+)?"
    r"\b(?:daily|every\s?day|week\s?days?|week\s?ends?|work\s?days?"
    r"|" + _DAY_WORD + r"(?:\s*(?:,|and|&|/|-|to|through|thru)\s*" + _DAY_WORD + r")*)\b"
)


def split_repeat(text: str) -> tuple[str, Optional[tuple[int, ...]]]:
    """Pull a repeat rule out of a "when" phrase: "7:30 every weekday" -> ("7:30", Mon-Fri)."""
    t = _normalize(text)
    for match in _REPEAT_SPAN.finditer(t):
        span = match.group(0)
        marker = re.search(r"\b(every|each|repeat|daily|everyday|weekdays?|weekends?|workdays?|work days?)\b", span) \
            or re.search(r"(?:mon|tues|wednes|thurs|fri|satur|sun)days\b", span) \
            or re.search(r"[a-z]\s*(?:,|&|/|-|\band\b|\bto\b|\bthrough\b|\bthru\b)\s*[a-z]", span)
        if not marker:
            continue
        rest = (t[:match.start()] + " " + t[match.end():]).strip(" ,")
        return re.sub(r"\s+", " ", rest), parse_days(span)
    return t, None


# --- entry point --------------------------------------------------------------------------------


def next_occurrence(wall: str, days: tuple[int, ...], after: datetime) -> datetime:
    hour, minute = (int(p) for p in wall.split(":"))
    tz = after.tzinfo
    for offset in range(0, 8):
        day = after.date() + timedelta(days=offset)
        if day.weekday() in days:
            when = at_local(day, hour, minute, tz)
            if when.timestamp() > after.timestamp():
                return when
    raise ParseError("no upcoming day for that repeat rule")  # unreachable with a non-empty rule


def parse(when: str, *, repeat: Optional[str] = None, now: Optional[datetime] = None,
          tz: Optional[tzinfo] = None, bare_unit: Optional[float] = None) -> Schedule:
    """Resolve a user phrase to a ``Schedule``. Raises ``ParseError`` with a readable reason."""
    tz = tz or (now.tzinfo if now is not None else local_tz())
    now = (now or datetime.now(tz)).astimezone(tz)
    if not (when or "").strip():
        raise ParseError("say when: a length like 10m or a time like 7:30am")
    if repeat is not None and repeat.strip():
        rest, days = _normalize(when), parse_days(repeat)
    else:
        rest, days = split_repeat(when)
    if days:
        wall = parse_wall(rest)
        return Schedule(due=next_occurrence(wall, days, now), kind="alarm", wall=wall, days=days)
    seconds = parse_duration(rest, bare_unit=bare_unit)
    if seconds is not None:
        # Epoch arithmetic: aware-datetime + timedelta is wall-clock math and drifts an hour across DST.
        return Schedule(due=datetime.fromtimestamp(now.timestamp() + seconds, tz), kind="timer", duration=seconds)
    try:
        due, wall = parse_clock(rest, now)
    except ParseError as exc:
        raise ParseError(f"{exc}. Try a length like 10m / 1h30m or a time like 7:30am, 19:00, "
                         "tomorrow 6:45") from None
    return Schedule(due=due, kind="alarm", wall=wall)


# --- formatting ---------------------------------------------------------------------------------


def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = [f"{days}d"] if days else []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs and not days and not hours:
        parts.append(f"{secs}s")
    return " ".join(parts) or "0s"


def fmt_days(days: Optional[tuple[int, ...] | list[int]]) -> str:
    if not days:
        return "once"
    days = tuple(sorted(days))
    if days == tuple(range(7)):
        return "daily"
    if days == (0, 1, 2, 3, 4):
        return "weekdays"
    if days == (5, 6):
        return "weekends"
    return ", ".join(DAY_SHORT[d] for d in days)


def fmt_clock(when: datetime) -> str:
    return when.strftime("%I:%M %p").lstrip("0")


def fmt_due(when: datetime, now: datetime) -> str:
    when = when.astimezone(now.tzinfo)
    clock = fmt_clock(when)
    delta = (when.date() - now.date()).days
    if delta == 0:
        return f"{clock} today"
    if delta == 1:
        return f"{clock} tomorrow"
    if 1 < delta < 7:
        return f"{clock} {DAY_SHORT[when.weekday()]}"
    return f"{clock} {when.strftime('%b')} {when.day}"
