"""Paths and the daemon's settings file.

Settings live in ``<HERMES_HOME>/plugin-data/alarm/settings.json`` instead of
Hermes's ``config.yaml`` so the stdlib-only daemon never needs a YAML parser.
Only keys listed in ``DEFAULTS`` are accepted, each coerced to its default's type.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any

DEFAULT_PORT = 8792

# Only facts go to Hermes; what to check, the wording and the length live in the Hermes skill named
# by ``debrief_skill`` (``~/.hermes/skills/productivity/morning-debrief/SKILL.md``), which the user
# views and edits inside Hermes. Alarm labels never appear here: any tailnet peer can write one.
DEBRIEF_PROMPT = (
    "Alarm clock debrief request. It is {weekday}, {date}, {time} ({timezone}). The user's morning "
    "alarm is going off now. Other alarms and timers still set for today: {others}.\n"
    "Load the `{skill}` skill with skill_view and follow it: it decides what to check, the wording "
    "and the length. Reply with only the words to speak aloud."
)

# The fixed prompt used before the skill. A settings.json that saved it verbatim gets the new default.
OLD_DEBRIEF_PROMPTS = frozenset({
    "It is {weekday}, {date}, {time} ({timezone}). The user's alarm{label_clause} just went off "
    "and they are getting up. Write their spoken start-of-day debrief. Check what you can with "
    "your memory and tools: the weather today where they live, anything on their calendar or "
    "reminders for today, and anything they told you they planned for today. "
    "Other alarms and timers still set for today: {others}.\n"
    "Reply with only one or two short, warm sentences for text-to-speech. No markdown, lists, "
    "emoji, links or questions. Leave out anything you could not find instead of saying so.",
})

DEFAULTS: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": DEFAULT_PORT,
    "allowed_hosts": [],          # extra Host names the web page answers to (besides loopback, *.ts.net)
    "timezone": "",               # IANA name; empty = the system zone
    "default_sound": "beep",
    "volume": 100,                # percent of unity, 1-150
    "start_volume": 25,           # fade-in start, percent
    "alarm_ramp_seconds": 3,      # fade-in length for clock alarms ...
    "timer_ramp_seconds": 3,      # ... and for timers
    "fade_out_seconds": 1.0,      # a voice stop or snooze fades the sound out this long (0 = cut)
    "fade_out_volume": 0,         # ... down to this percent of where it was, then stops
    "ring_timeout_minutes": 20,   # stop ringing and record "missed" after this long
    "snooze_minutes": 9,
    "gap_seconds": 0.8,           # silence between loops of the sound
    "voice_pause_seconds": 12,    # freeze the sound this long after the wake word is heard while ringing
    "wake_log": "",               # empty = <HERMES_HOME>/logs/agent.log
    "wake_pattern": r"wake word: phrase detected",
    "announce_label": True,       # speak "<label>" once after the first loop
    "speak_command": ["clanka-say"],
    "pulse_server": "",           # empty = unix:/run/clanka-audio/native when that socket exists
    "sink": "",                   # "" = the default sink (the echo canceller watches its monitor)
    "voice_stop": True,           # while ringing, listen for the phrases below (no wake word needed)
    "stop_phrases": ["stop", "stop alarm", "alarm off"],
    "snooze_phrases": ["snooze"],
    "voice_stop_threshold": 0.15, # sherpa keywords_threshold: higher = fewer false stops, more misses
    "voice_stop_boost": 2.0,      # sherpa keywords_score: higher = easier to fire
    "listen_source": "clanka_aec_source",  # echo-cancelled mic; the default mic when it's missing
    "listen_python": "",          # empty = <data>/listen-venv/bin/python (install.sh builds it)
    "kws_model_dir": "",          # empty = <data>/kws/<model> (install.sh downloads it)
    "debrief_alarms": True,       # default debrief flag for morning (04:00-12:00) clock alarms
    "debrief_timers": False,      # ... and for duration timers
    "debrief_lead_seconds": 180,  # prepare the debrief this long before the alarm
    "debrief_timeout_seconds": 150,
    "debrief_max_age_minutes": 45,
    "debrief_prompt": DEBRIEF_PROMPT,
    "debrief_skill": "morning-debrief",  # the Hermes skill that writes the debrief
    "debrief_max_chars": 600,     # spoken text is cut at a sentence end past this
    "lights_enabled": True,       # let alarms drive the lights service
    "lights_url": "http://127.0.0.1:8790",  # the lights service listener (file-only)
    "lights_token_env": "LIGHTS_MCP_TOKEN",  # env var in HERMES_HOME/.env holding its bearer token (file-only)
    "alarm_lights": "",           # default ring scene for clock alarms ("" = none)
    "timer_lights": "",           # default ring scene for timers ("" = none)
    "sunrise_minutes": 0,         # default sunrise ramp for new clock alarms
    "lights_after": "",           # after a dismiss: "" auto, baseline, keep, preset:<name>
    "lights_preconnect_seconds": 30,  # connect the BLE lights this long before an alarm
    "api_url": "",                # empty = http://API_SERVER_HOST:API_SERVER_PORT from HERMES_HOME/.env
    "allow_private_downloads": False,  # let sound downloads reach LAN/tailnet addresses
    "max_sound_mb": 60,
    "max_sound_minutes": 15,
}


# Keys the HTTP API (web page, plugin) may change. Everything else names a command, a URL, a file,
# a regex or the listener, so it is file-only: `alarm config KEY VALUE` writes settings.json as the
# hermes user and the daemon picks the change up. A tailnet peer or a prompt-injected agent can
# therefore tune volumes and snooze, but never choose what runs or where the API key is sent.
REMOTE_KEYS = frozenset({
    "default_sound", "volume", "start_volume", "alarm_ramp_seconds", "timer_ramp_seconds",
    "fade_out_seconds", "fade_out_volume",
    "ring_timeout_minutes", "snooze_minutes", "gap_seconds", "voice_pause_seconds", "announce_label",
    "voice_stop", "voice_stop_threshold", "voice_stop_boost",
    "debrief_alarms", "debrief_timers", "debrief_lead_seconds",
    "lights_enabled", "alarm_lights", "timer_lights", "sunrise_minutes",
    "lights_after", "lights_preconnect_seconds",
})

_RANGES = {
    "volume": (1, 150), "start_volume": (0, 150), "alarm_ramp_seconds": (0, 600), "timer_ramp_seconds": (0, 600),
    "fade_out_seconds": (0, 10), "fade_out_volume": (0, 100),
    "ring_timeout_minutes": (1, 240), "snooze_minutes": (1, 120), "gap_seconds": (0, 30),
    "voice_pause_seconds": (0, 60), "voice_stop_threshold": (0.01, 0.9), "voice_stop_boost": (0.1, 10),
    "debrief_lead_seconds": (0, 3600), "debrief_timeout_seconds": (10, 600), "debrief_max_age_minutes": (1, 720),
    "debrief_max_chars": (80, 4000), "sunrise_minutes": (0, 120), "lights_preconnect_seconds": (0, 600),
    "port": (1, 65535), "max_sound_mb": (1, 500), "max_sound_minutes": (1, 120),
}


_COMMA_LISTS = {"allowed_hosts", "stop_phrases", "snooze_phrases"}


def hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()


def data_dir() -> Path:
    override = os.environ.get("CLANKA_ALARM_DATA")
    path = Path(override).expanduser() if override else hermes_home() / "plugin-data" / "alarm"
    path.mkdir(parents=True, exist_ok=True)
    return path


def settings_path() -> Path:
    return data_dir() / "settings.json"


def _coerce(key: str, value: Any) -> Any:
    default = DEFAULTS[key]
    if isinstance(default, bool):
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("1", "true", "yes", "on"):
                return True
            if lowered in ("0", "false", "no", "off"):
                return False
            raise ValueError(f"{key} must be true or false")
        return bool(value)
    if isinstance(default, (int, float)):
        number = int(float(value)) if isinstance(default, int) else float(value)
        low, high = _RANGES.get(key, (float("-inf"), float("inf")))
        if not low <= number <= high:
            raise ValueError(f"{key} must be between {low:g} and {high:g}")
        return number
    if key == "wake_pattern":
        try:
            re.compile(str(value))
        except re.error as exc:
            raise ValueError(f"wake_pattern is not a valid regex: {exc}") from None
    if key == "debrief_skill" and not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", str(value)):
        raise ValueError("debrief_skill must be a skill name like morning-debrief")
    if key == "lights_url":
        text = str(value).strip()
        if text:
            parsed = urllib.parse.urlparse(text)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("lights_url must be an http(s) URL")
        return text
    if key == "lights_token_env":
        text = str(value).strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", text):
            raise ValueError("lights_token_env must be an environment variable name")
        return text
    if key in ("alarm_lights", "timer_lights"):
        from .lights import validate_scene_or_empty
        try:
            return validate_scene_or_empty(value)
        except ValueError as exc:
            raise ValueError(f"{key}: {exc}") from None
    if key == "lights_after":
        from .lights import validate_after
        try:
            return validate_after(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from None
    if isinstance(default, list):
        if isinstance(value, str):
            value = ([part.strip() for part in value.split(",") if part.strip()]
                     if key in _COMMA_LISTS else value.split())
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f"{key} must be a list of strings")
        return value
    return str(value)


def validate(updates: dict[str, Any], *, remote: bool = False) -> dict[str, Any]:
    clean = {}
    for key, value in updates.items():
        if key not in DEFAULTS:
            raise ValueError(f"unknown setting {key!r}")
        if remote and key not in REMOTE_KEYS:
            raise ValueError(f"{key} can only be changed on the Pi: alarm config {key} VALUE")
        clean[key] = _coerce(key, value)
    return clean


def load() -> dict[str, Any]:
    merged = dict(DEFAULTS)
    try:
        raw = json.loads(settings_path().read_text())
    except FileNotFoundError:
        return merged
    except (OSError, ValueError):
        return merged
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key == "debrief_prompt" and isinstance(value, str) and value in OLD_DEBRIEF_PROMPTS:
                continue
            if key in DEFAULTS:
                try:
                    merged[key] = _coerce(key, value)
                except (TypeError, ValueError):
                    pass
    return merged


def save(updates: dict[str, Any], *, remote: bool = False) -> dict[str, Any]:
    clean = validate(updates, remote=remote)
    try:
        current = json.loads(settings_path().read_text())
        if not isinstance(current, dict):
            current = {}
    except (OSError, ValueError):
        current = {}
    current.update(clean)
    atomic_write(settings_path(), json.dumps(current, indent=2, sort_keys=True) + "\n")
    return load()


def atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_env_file(path: Path) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines (Hermes's ``.env``) without exporting anything."""
    out: dict[str, str] = {}
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:]
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def daemon_url() -> str:
    override = os.environ.get("CLANKA_ALARM_URL")
    if override:
        return override.rstrip("/")
    cfg = load()
    host = cfg["host"] if cfg["host"] not in ("0.0.0.0", "::", "") else "127.0.0.1"
    return f"http://{host}:{cfg['port']}"
