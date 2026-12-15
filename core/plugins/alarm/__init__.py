"""alarm: timers and alarms that ring on the Pi speaker until you stop them.

The plugin is a thin client. ``alarmd`` (``clanka_alarm/daemon.py``, run by
``hermes-alarm.service``) owns the alarms, the clock and the speaker, so nothing
here has to outlive a chat session. This module registers:

* tools ``timer_start``, ``timer_list``, ``timer_dismiss``, ``timer_update``, ``timer_sounds``;
* a ``pre_llm_call`` hook that stops or snoozes a ringing alarm on a short
  "stop" / "snooze" message (typed or spoken) without a model call;
* ``/alarm`` (works mid-turn) and ``hermes alarm`` (the same CLI as ``alarm``).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .clanka_alarm import cli as alarm_cli
from .clanka_alarm import voice
from .clanka_alarm.client import ApiError, Client, DaemonDown, seg

log = logging.getLogger(__name__)

TOOLSET = "alarm"

_WHEN = {
    "type": "string",
    "description": (
        "When it should ring. A length: '10m', '90s', '1h30m', 'half an hour'. Or a clock time in the "
        "user's local zone: '7:30am', '19:30', 'tomorrow 6:45', 'friday 8am', 'noon'. Resolve am/pm "
        "yourself when the user's meaning is clear; a bare '7:30' means whichever of 07:30/19:30 comes next."
    ),
}
_REPEAT = {"type": "string", "description": "Repeat rule for a clock alarm: 'daily', 'weekdays', 'weekends', or days "
                                          "like 'mon,wed,fri'. Omit for a one-off."}
_ID = {"type": "string", "description": "Alarm id from timer_list (or its exact label)."}
_LIGHTS = {
    "type": "string",
    "description": (
        "Light scene when it rings: 'pulse' (pulsing lights), 'rainbow', 'strobe', '#rrggbb' for a custom "
        "colour, 'preset:<name>' for a saved preset, or 'none' for no lights. So 'pulsing lights' -> 'pulse', "
        "'rainbow lights' -> 'rainbow'. Omit for the default."
    ),
}
_SUNRISE = {
    "type": "integer", "minimum": 0, "maximum": 120,
    "description": (
        "Clock alarms only: minutes of gradual sunrise light ramp before the alarm rings (0-120). So "
        "'a 20-minute sunrise' -> 20. Omit for the default; 0 turns it off."
    ),
}


def _schema(name: str, description: str, properties: dict, required: tuple = ()) -> dict:
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": list(required)}}


TIMER_START = _schema("timer_start", (
    "Set a timer or alarm that rings on the home speaker until the user stops it. Use for 'set a timer for "
    "10 minutes', 'wake me up at 7', 'wake me at 7 with a 20-minute sunrise and pulsing lights', 'alarm every "
    "weekday at 6:30'. Returns the resolved time; tell the user that time back so a misheard request is caught."
), {
    "when": _WHEN,
    "label": {"type": "string", "description": "Short name, e.g. 'pasta' or 'wake up'. Spoken when it rings."},
    "repeat": _REPEAT,
    "sound": {"type": "string", "description": "Sound name from timer_sounds; omit for the default."},
    "debrief": {"type": "boolean", "description": "Speak a one-or-two sentence debrief of the day after it is "
                                                  "stopped. Defaults on for morning clock alarms (04:00-12:00), off otherwise."},
    "lights": _LIGHTS,
    "sunrise_minutes": _SUNRISE,
}, ("when",))

TIMER_LIST = _schema("timer_list", (
    "List timers and alarms with ids, ring times, time remaining, repeat rules and whether one is ringing now. "
    "Use for 'how long is left on my timer', 'what alarms do I have', or to find an id."
), {})

TIMER_DISMISS = _schema("timer_dismiss", (
    "Stop a ringing alarm or timer, snooze it, or cancel one that hasn't rung yet. With no id it stops "
    "everything that is ringing. With an id of a pending one-off it cancels it; a pending repeating alarm skips "
    "only its next occurrence (use timer_update delete=true to remove it). If the result has a 'debrief', say "
    "that text to the user as your whole reply."
), {
    "id": _ID,
    "snooze_minutes": {"type": "number", "description": "Snooze the ringing alarm for this many minutes instead."},
    "snooze": {"type": "boolean", "description": "Snooze for the default length instead of stopping."},
})

TIMER_UPDATE = _schema("timer_update", (
    "Change an existing alarm: turn it on or off, rename it, move it, change its repeat rule, sound, lights "
    "or sunrise, or delete it."
), {
    "id": _ID,
    "enabled": {"type": "boolean"},
    "label": {"type": "string"},
    "when": _WHEN,
    "repeat": {"type": "string", "description": "New repeat rule, or 'once' to stop repeating."},
    "sound": {"type": "string", "description": "Sound name, or '' for the default."},
    "debrief": {"type": "boolean"},
    "lights": _LIGHTS,
    "sunrise_minutes": _SUNRISE,
    "delete": {"type": "boolean", "description": "Remove the alarm entirely."},
}, ("id",))

TIMER_SOUNDS = _schema("timer_sounds", (
    "Manage alarm sounds: list them, download an audio file (mp3, wav, ogg, flac, m4a) from an http(s) URL into "
    "the sound library, remove one, set the default, or play one once as a test. For a file already on this "
    "machine, run `alarm sounds add <path> --name <name>` in the terminal instead (`alarm --help` lists every "
    "command)."
), {
    "action": {"type": "string", "enum": ["list", "add", "remove", "set_default", "test"]},
    "url": {"type": "string", "description": "For add: direct link to the audio file."},
    "name": {"type": "string", "description": "Sound name (for add: optional new name)."},
}, ("action",))


# --- handlers -----------------------------------------------------------------------------------


def _brief(a: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "label", "kind", "state", "enabled", "due_iso", "due_text", "remaining_text", "repeat_text",
            "sound", "debrief", "lights", "sunrise_minutes")
    return {k: a.get(k) for k in keys if a.get(k) not in (None, "")}


def _guard(fn):
    def handler(args: dict, **kwargs: Any) -> str:
        try:
            return json.dumps(fn(args or {}))
        except DaemonDown as exc:
            return json.dumps({"error": str(exc)})
        except ApiError as exc:
            return json.dumps({"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - tools must return JSON, never raise
            log.exception("alarm tool failed")
            return json.dumps({"error": f"alarm tool failed: {exc}"})
    handler.__name__ = fn.__name__
    return handler


@_guard
def timer_start(args: dict) -> dict:
    body = {k: args.get(k) for k in ("when", "label", "repeat", "sound", "debrief", "lights", "sunrise_minutes")
            if args.get(k) not in (None, "")}
    alarm = Client().post("/api/alarms", {**body, "source": "tool"})["alarm"]
    if alarm.get("days"):
        message = (f"Alarm set {alarm['repeat_text']}; the next one rings {alarm['due_text']} "
                   f"(in {alarm['remaining_text']}).")
    else:
        kind = "Alarm" if alarm["kind"] == "alarm" else "Timer"
        message = f"{kind} set for {alarm['due_text']} (in {alarm['remaining_text']})."
    return {"set": _brief(alarm), "message": message}


@_guard
def timer_list(args: dict) -> dict:
    state = Client().state()
    recent = [h for h in state.get("history", []) if h.get("event") in ("missed", "dismissed", "rang")][:5]
    out = {
        "now": state.get("now_text"), "timezone": state.get("timezone"),
        "ringing": [_brief(a) for a in state.get("ringing", [])],
        "alarms": [_brief(a) for a in state.get("alarms", [])],
        "default_sound": state.get("default_sound"),
        "recent": [{k: h.get(k) for k in ("id", "label", "event", "at_text")} for h in recent],
    }
    problem = (state.get("player") or {}).get("audio_problem")
    if problem:
        out["audio_problem"] = problem
    return out


@_guard
def timer_dismiss(args: dict) -> dict:
    client = Client(timeout=30)
    ident = (args.get("id") or "").strip()
    if args.get("snooze") or args.get("snooze_minutes"):
        result = client.post("/api/snooze", {"ids": [ident] if ident else None, "minutes": args.get("snooze_minutes"),
                                             "source": "tool"})
        if not result["snoozed"]:
            return {"snoozed": [], "message": "Nothing is ringing."}
        return {"snoozed": [_brief(a) for a in result["snoozed"]],
                "message": f"Snoozed until {result['snoozed'][0]['due_text']}."}
    if ident:
        state = client.state()
        by_id = [a for a in state["alarms"] if a["id"] == ident.lower()]
        by_label = [a for a in state["alarms"] if (a.get("label") or "").lower() == ident.lower()]
        if not by_id and len(by_label) > 1:
            return {"error": f"{len(by_label)} alarms are labelled {ident!r}; pass the id instead",
                    "matches": [_brief(a) for a in by_label]}
        match = (by_id or by_label or [None])[0]
        if match is not None and match["state"] != "ringing":
            if match.get("days"):
                alarm = client.post("/api/alarms/" + seg(match["id"]), {"skip_next": True, "source": "tool"})["alarm"]
                return {"skipped": _brief(alarm), "message": f"Skipped once; next ring {alarm['due_text']}."}
            deleted = client.post("/api/alarms/" + seg(match["id"]), {"delete": True, "source": "tool"})["deleted"]
            return {"cancelled": _brief(deleted), "message": "Cancelled."}
    result = client.post("/api/dismiss", {"ids": [ident] if ident else None, "source": "tool",
                                          "debrief": "return", "wait": 20})
    if not result["dismissed"]:
        return {"dismissed": [], "message": "Nothing is ringing."}
    out: dict[str, Any] = {"dismissed": [_brief(a) for a in result["dismissed"]], "message": "Alarm off."}
    if result.get("debrief"):
        out["debrief"] = result["debrief"]
        out["message"] = "Alarm off. Say the debrief to the user as your whole reply, word for word."
    elif result.get("debrief_pending"):
        out["message"] = "Alarm off. The debrief will be spoken on the speaker when it's ready; just confirm briefly."
    return out


@_guard
def timer_update(args: dict) -> dict:
    ident = (args.get("id") or "").strip()
    if not ident:
        return {"error": "id is required"}
    body = {k: args[k] for k in ("enabled", "label", "when", "repeat", "sound", "debrief", "lights",
                                 "sunrise_minutes", "delete") if k in args}
    result = Client().post("/api/alarms/" + seg(ident), {**body, "source": "tool"})
    if "deleted" in result:
        return {"deleted": _brief(result["deleted"])}
    return {"updated": _brief(result["alarm"])}


@_guard
def timer_sounds(args: dict) -> dict:
    client = Client(timeout=180)
    action = args.get("action") or "list"
    name = (args.get("name") or "").strip()
    if action == "list":
        return {"sounds": [{k: s.get(k) for k in ("name", "builtin", "default", "duration_s")}
                           for s in client.get("/api/sounds")["sounds"]]}
    if action == "add":
        if not args.get("url"):
            return {"error": "add needs a url (a direct link to an audio file)"}
        return client.post("/api/sounds", {"url": args["url"], "name": name})
    if not name:
        return {"error": f"{action} needs a sound name"}
    if action == "remove":
        return client.post("/api/sounds/" + seg(name), {"delete": True})
    if action == "set_default":
        return client.post("/api/sounds/" + seg(name), {"default": True})
    if action == "test":
        return client.post("/api/test", {"sound": name})
    return {"error": f"unknown action {action}"}


# --- hook and commands --------------------------------------------------------------------------


def on_pre_llm_call(session_id: str = "", user_message: Any = None, platform: str = "", **kwargs: Any):
    """Stop/snooze a ringing alarm on "stop" / "snooze" without a model call. Fails open."""
    verdict = voice.classify(user_message)
    if verdict is None:
        return None
    try:
        client = Client(timeout=1.5)
        if not client.state(timeout=1.5).get("ringing"):
            return None
        action, minutes = verdict
        source = f"chat:{platform or 'unknown'}"
        if action == "snooze":
            done = client.post("/api/snooze", {"minutes": minutes, "source": source}, timeout=5)["snoozed"]
            if not done:
                return None
            return {"action": "block", "message": f"Snoozed until {done[0]['due_text']}."}
        result = client.post("/api/dismiss", {"source": source, "debrief": "speak"}, timeout=5)
        if not result["dismissed"]:
            return None
        message = "Alarm off." + (" Here's your debrief." if result.get("debrief_pending") else "")
        return {"action": "block", "message": message}
    except (DaemonDown, ApiError, KeyError, ValueError):
        return None
    except Exception:  # noqa: BLE001 - never break a turn
        log.exception("alarm pre_llm_call hook failed")
        return None


_SLASH_HELP = "/alarm [list | stop | snooze [min] | set <when> [label] | timer <len> [label] | cancel <id> | sounds]"


def slash_command(raw_args: str) -> str:
    words = (raw_args or "").split()
    cmd = (words[0].lower() if words else "list")
    rest = words[1:]
    client = Client(timeout=10)
    try:
        if cmd in ("list", "ls", "status"):
            alarms = client.state()["alarms"]
            return "\n".join(alarm_cli._line(a) for a in alarms) or "No alarms or timers."
        if cmd in ("stop", "dismiss", "off"):
            result = client.post("/api/dismiss", {"ids": rest or None, "source": "slash", "debrief": "speak"})
            return ("Stopped " + ", ".join(a["label"] or a["id"] for a in result["dismissed"])) if result["dismissed"] \
                else "Nothing is ringing."
        if cmd == "snooze":
            minutes = float(rest[0]) if rest and rest[0].replace(".", "", 1).isdigit() else None
            result = client.post("/api/snooze", {"minutes": minutes, "source": "slash"})
            return ("Snoozed until " + result["snoozed"][0]["due_text"]) if result["snoozed"] else "Nothing is ringing."
        if cmd in ("set", "timer") and rest:
            if cmd == "timer":
                body = {"when": rest[0], "label": " ".join(rest[1:]), "bare_minutes": True}
            else:
                when, label = _split_when_label(rest)
                body = {"when": when, "label": label}
            alarm = client.post("/api/alarms", {**body, "source": "slash"})["alarm"]
            return "Set " + alarm_cli._line(alarm)
        if cmd in ("cancel", "rm", "delete") and rest:
            return "Deleted " + alarm_cli._line(client.post("/api/alarms/" + seg(rest[0]), {"delete": True})["deleted"])
        if cmd == "sounds":
            return ", ".join(("*" if s["default"] else "") + s["name"] for s in client.get("/api/sounds")["sounds"])
        return _SLASH_HELP
    except (DaemonDown, ApiError) as exc:
        return f"alarm: {exc}"


def _split_when_label(words: list[str]) -> tuple[str, str]:
    """``set 7:30am wake up`` -> ("7:30am", "wake up"): the longest prefix that parses is the time."""
    from .clanka_alarm import timeparse
    for cut in range(len(words), 0, -1):
        try:
            timeparse.parse(" ".join(words[:cut]))
            return " ".join(words[:cut]), " ".join(words[cut:])
        except timeparse.ParseError:
            continue
    return " ".join(words), ""


def _cli_handler(args) -> None:
    raise SystemExit(alarm_cli.run(args))


def register(ctx) -> None:
    for name, schema, handler, emoji in (
        ("timer_start", TIMER_START, timer_start, "⏰"),
        ("timer_list", TIMER_LIST, timer_list, "⏱️"),
        ("timer_dismiss", TIMER_DISMISS, timer_dismiss, "🔕"),
        ("timer_update", TIMER_UPDATE, timer_update, "⏰"),
        ("timer_sounds", TIMER_SOUNDS, timer_sounds, "🔔"),
    ):
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema, handler=handler, emoji=emoji)
    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_command("alarm", handler=slash_command, description="Alarms and timers on the Pi speaker",
                         args_hint="[list|stop|snooze|set|timer|cancel|sounds]", busy_policy="dispatch")
    ctx.register_cli_command(name="alarm", help="Timers and alarms on the Pi speaker",
                             description="Same commands as the standalone `alarm` CLI.",
                             setup_fn=alarm_cli.build_parser, handler_fn=_cli_handler)


__all__ = ["register"]
