"""``alarm``: the command line for people and for Hermes's terminal tool.

    alarm set 7:30am -l "wake up" -r weekdays     alarm timer 10m pasta
    alarm                                          alarm stop | alarm snooze -m 5
    alarm sounds add https://example.com/rooster.mp3 --name rooster
    alarm sounds default rooster                   alarm debrief

Also available as ``hermes alarm ...`` once the plugin is enabled.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

from . import settings as settings_mod
from .client import ApiError, Client, DaemonDown, seg

EPILOG = """examples:
  alarm set 7:30am -l "wake up" -r weekdays   repeating alarm (Mon-Fri)
  alarm set 7:00am --sunrise 20 --lights pulse  sunrise ramp and pulsing lights
  alarm set tomorrow 6:45                     one-off alarm
  alarm timer 10m pasta                       timer with a label (a bare number = minutes)
  alarm                                       list everything with ids and time left
  alarm stop                                  stop whatever is ringing (alarm stop ID for one)
  alarm snooze -m 5                           snooze what is ringing
  alarm cancel ID | alarm skip ID             remove one / skip a repeating alarm's next day
  alarm disable ID | alarm enable ID
  alarm sounds add ~/rooster.mp3              add a sound (path or http(s) URL)
  alarm sounds default rooster                use it for every alarm without its own sound
"""


def _line(a: dict[str, Any]) -> str:
    bits = [f"[{a['id']}]"]
    if a["state"] == "ringing":
        bits.append(f"RINGING {a.get('ringing_for_s') or 0}s")
    elif a["state"] == "snoozed":
        bits.append(f"snoozed until {a['due_text']}")
    else:
        bits.append(a["due_text"])
    if a["kind"] == "timer" and a["state"] == "pending":
        bits.append(f"timer {a['remaining_text']} left")
    elif a["state"] != "ringing":
        bits.append(f"in {a['remaining_text']}")
    if a.get("days"):
        bits.append(a["repeat_text"])
    if a.get("label"):
        bits.append(json.dumps(a["label"]))
    if a.get("sound"):
        bits.append(f"sound={a['sound']}")
    if a.get("debrief"):
        bits.append("debrief")
    light_bits = []
    sunrise = a.get("sunrise_effective")
    if sunrise is None:
        sunrise = a.get("sunrise_minutes")
    if a.get("kind") != "timer" and sunrise:
        light_bits.append(f"sunrise {sunrise}m")
    lights = a.get("lights_effective")
    if lights is None:
        lights = a.get("lights")
    if lights and lights != "none":
        light_bits.append(f"lights {lights}")
    elif a.get("lights") == "none":
        light_bits.append("lights none")
    if light_bits:
        bits.append(", ".join(light_bits))
    if not a.get("enabled", True):
        bits.append("(disabled)")
    return "  ".join(bits)


def _print_alarms(alarms: list[dict[str, Any]]) -> None:
    if not alarms:
        print("No alarms or timers.")
    for alarm in alarms:
        print(_line(alarm))


def build_parser(parser: Optional[argparse.ArgumentParser] = None) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(prog="alarm", description="Timers and alarms on the Pi speaker.",
                                               epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="print raw JSON")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print raw JSON")
    sub = parser.add_subparsers(dest="alarm_cmd", metavar="COMMAND")
    _add = sub.add_parser

    def add_parser(name, **kw):
        return _add(name, parents=[common], **kw)

    sub.add_parser = add_parser  # type: ignore[method-assign]

    p = sub.add_parser("set", help="set an alarm or timer", aliases=["add", "new"])
    p.add_argument("when", nargs="+", help='e.g. 7:30am, 19:00, "tomorrow 6:45", 10m, "1h 30m"')
    p.add_argument("-l", "--label")
    p.add_argument("-r", "--repeat", help="daily, weekdays, weekends, mon,wed,fri")
    p.add_argument("-s", "--sound")
    p.add_argument("--debrief", dest="debrief", action="store_true", default=None, help="speak a debrief after")
    p.add_argument("--no-debrief", dest="debrief", action="store_false")
    p.add_argument("--volume", type=int, help="percent, 1-150")
    p.add_argument("--ramp", type=int, help="seconds to fade in")
    p.add_argument("--from", dest="start_volume", type=int, help="percent the fade-in starts at")
    p.add_argument("--lights", help="ring scene: none, pulse, rainbow, strobe, #rrggbb or preset:<name>")
    p.add_argument("--sunrise", "--sunrise-minutes", dest="sunrise_minutes", type=int,
                   help="sunrise ramp length in minutes, 0-120 (clock alarms)")

    p = sub.add_parser("timer", help="start a timer: alarm timer 10m [label]")
    p.add_argument("duration")
    p.add_argument("label", nargs="*")
    p.add_argument("-s", "--sound")
    p.add_argument("--lights", help="ring scene: none, pulse, rainbow, strobe, #rrggbb or preset:<name>")

    sub.add_parser("list", aliases=["ls"], help="list alarms and timers (default)")
    sub.add_parser("status", help="ringing state, audio health, next alarm")

    p = sub.add_parser("stop", aliases=["dismiss", "off"], help="stop ringing (all, or the given ids)")
    p.add_argument("ids", nargs="*")
    p.add_argument("--no-debrief", action="store_true", help="skip the spoken debrief")

    p = sub.add_parser("snooze", help="snooze what is ringing")
    p.add_argument("ids", nargs="*")
    p.add_argument("-m", "--minutes", type=float)

    for name, help_text in (("cancel", "delete an alarm or timer"), ("skip", "skip a repeating alarm's next day"),
                            ("enable", "turn an alarm on"), ("disable", "turn an alarm off")):
        p = sub.add_parser(name, help=help_text, aliases=["rm", "delete"] if name == "cancel" else [])
        p.add_argument("id", help="id or exact label")

    p = sub.add_parser("edit", aliases=["update"], help="change an alarm")
    p.add_argument("id")
    p.add_argument("--when")
    p.add_argument("-l", "--label")
    p.add_argument("-r", "--repeat", help='new repeat rule ("once" to stop repeating)')
    p.add_argument("-s", "--sound", help='sound name ("" = default)')
    p.add_argument("--debrief", dest="debrief", action="store_true", default=None)
    p.add_argument("--no-debrief", dest="debrief", action="store_false")
    p.add_argument("--volume", type=int)
    p.add_argument("--ramp", type=int)
    p.add_argument("--from", dest="start_volume", type=int)
    p.add_argument("--lights", help="ring scene: none, pulse, rainbow, strobe, #rrggbb or preset:<name>")
    p.add_argument("--sunrise", "--sunrise-minutes", dest="sunrise_minutes", type=int,
                   help="sunrise ramp length in minutes, 0-120")

    p = sub.add_parser("sounds", help="list, add, remove, test sounds")
    p.add_argument("action", nargs="?", default="list", choices=["list", "add", "rm", "remove", "default", "test", "stop"])
    p.add_argument("target", nargs="?", help="URL or file (add), or sound name")
    p.add_argument("-n", "--name")
    p.add_argument("--replace", action="store_true")

    p = sub.add_parser("debrief", help="make (and optionally speak) a debrief now")
    p.add_argument("--speak", action="store_true")

    p = sub.add_parser("config", help="show or change settings: alarm config [key [value]]")
    p.add_argument("key", nargs="?")
    p.add_argument("value", nargs="*")

    p = sub.add_parser("daemon", help="run alarmd in the foreground")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("-v", "--verbose", action="store_true")

    sub.add_parser("url", help="print the web page address")
    return parser


def _fail(message: str, code: int = 1) -> int:
    print(f"alarm: {message}", file=sys.stderr)
    return code


def run(args: argparse.Namespace) -> int:
    cmd = getattr(args, "alarm_cmd", None) or "list"
    as_json = bool(getattr(args, "json", False))
    if cmd == "daemon":
        from .daemon import main as daemon_main
        argv = (["--host", args.host] if args.host else []) + (["--port", str(args.port)] if args.port else [])
        return daemon_main(argv + (["-v"] if args.verbose else []))
    if cmd == "url":
        port = settings_mod.load()["port"]
        if as_json:
            print(json.dumps({"local": f"http://127.0.0.1:{port}/", "tailnet_port": 8445}))
            return 0
        print(f"local:   http://127.0.0.1:{port}/")
        print("tailnet: https://<pi>.<tailnet>.ts.net:8445/  (after `tailscale serve --bg --https=8445 "
              f"{port}`)")
        return 0
    client = Client(timeout=30)
    try:
        return _run(client, cmd, args, as_json)
    except DaemonDown as exc:
        return _fail(str(exc), 2)
    except ApiError as exc:
        return _fail(str(exc))


def _out(as_json: bool, payload: Any, text: Optional[str] = None) -> None:
    if as_json or text is None:
        print(json.dumps(payload, indent=2))
    elif text:
        print(text)


def _run(client: Client, cmd: str, args: argparse.Namespace, as_json: bool) -> int:
    if cmd in ("list", "ls"):
        state = client.state()
        if as_json:
            _out(True, state["alarms"])
        else:
            _print_alarms(state["alarms"])
        return 0
    if cmd == "status":
        state = client.state()
        if as_json:
            _out(True, state)
            return 0
        ringing = state["ringing"]
        print("ringing: " + (", ".join(f"{a['id']} {a['label'] or a['kind']}" for a in ringing) if ringing else "nothing"))
        upcoming = [a for a in state["alarms"] if a["state"] != "ringing" and a["enabled"]]
        print("next:    " + (_line(min(upcoming, key=lambda a: a["due"])) if upcoming else "none"))
        player = state["player"]
        if player.get("paused_for"):
            print(f"paused:  {player['paused_for']}s (wake word)")
        if player.get("error") or player.get("audio_problem"):
            print(f"audio:   {player.get('audio_problem') or player.get('error')}")
        print(f"zone:    {state['timezone']}  default sound: {state['default_sound']}")
        return 0
    if cmd in ("set", "add", "new", "timer"):
        if cmd == "timer":
            body = {"when": args.duration, "label": " ".join(args.label), "sound": args.sound, "bare_minutes": True,
                    "lights": args.lights}
        else:
            body = {"when": " ".join(args.when), "label": args.label or "", "repeat": args.repeat, "sound": args.sound,
                    "debrief": args.debrief, "volume": args.volume, "ramp": args.ramp,
                    "start_volume": args.start_volume, "lights": args.lights,
                    "sunrise_minutes": args.sunrise_minutes}
        alarm = client.post("/api/alarms", {k: v for k, v in body.items() if v is not None})["alarm"]
        _out(as_json, alarm, "Set " + _line(alarm))
        return 0
    if cmd in ("stop", "dismiss", "off"):
        result = client.post("/api/dismiss", {"ids": args.ids or None, "source": "cli",
                                              "debrief": "none" if args.no_debrief else "speak"})
        names = [a["label"] or a["id"] for a in result["dismissed"]]
        text = ("Stopped " + ", ".join(names) + ("; debrief coming up" if result.get("debrief_pending") else "")) \
            if names else "Nothing was ringing."
        _out(as_json, result, text)
        return 0
    if cmd == "snooze":
        result = client.post("/api/snooze", {"ids": args.ids or None, "minutes": args.minutes, "source": "cli"})
        text = "\n".join("Snoozed " + _line(a) for a in result["snoozed"]) or "Nothing was ringing."
        _out(as_json, result, text)
        return 0
    if cmd in ("cancel", "rm", "delete"):
        result = client.post("/api/alarms/" + seg(args.id), {"delete": True, "source": "cli"})
        _out(as_json, result, "Deleted " + _line(result["deleted"]))
        return 0
    if cmd in ("skip", "enable", "disable"):
        body = {"skip_next": True} if cmd == "skip" else {"enabled": cmd == "enable"}
        alarm = client.post("/api/alarms/" + seg(args.id), {**body, "source": "cli"})["alarm"]
        _out(as_json, alarm, _line(alarm))
        return 0
    if cmd in ("edit", "update"):
        body = {"when": args.when, "label": args.label, "repeat": args.repeat, "sound": args.sound,
                "debrief": args.debrief, "volume": args.volume, "ramp": args.ramp,
                "start_volume": args.start_volume, "lights": args.lights,
                "sunrise_minutes": args.sunrise_minutes}
        alarm = client.post("/api/alarms/" + seg(args.id), {k: v for k, v in body.items() if v is not None})["alarm"]
        _out(as_json, alarm, _line(alarm))
        return 0
    if cmd == "sounds":
        return _sounds(client, args, as_json)
    if cmd == "debrief":
        print("Asking Hermes for a debrief (this can take a minute)...", file=sys.stderr)
        result = client.post("/api/debrief", {"speak": args.speak}, timeout=200)
        _out(as_json, result, f"{result['text']}" + ("" if result.get("source") == "agent" else "  [fallback]"))
        return 0
    if cmd == "config":
        return _config(client, args, as_json)
    return _fail(f"unknown command {cmd}")


def _sounds(client: Client, args: argparse.Namespace, as_json: bool) -> int:
    action = args.action
    if action == "list":
        sounds = client.get("/api/sounds")["sounds"]
        if as_json:
            _out(True, sounds)
            return 0
        for s in sounds:
            extra = "built-in" if s["builtin"] else f"{s['file']}" + (f", {s['duration_s']:.0f}s" if s.get("duration_s") else "")
            print(f"{'*' if s['default'] else ' '} {s['name']:<20} {extra}")
        print(f"(* = default; drop audio files into {settings_mod.data_dir() / 'sounds'} or use `alarm sounds add`)")
        return 0
    if action == "stop":
        _out(as_json, client.post("/api/test", {"stop": True}), "Stopped the preview")
        return 0
    if not args.target and action != "test":
        return _fail(f"sounds {action} needs a {'URL or file' if action == 'add' else 'sound name'}")
    if action == "add":
        target = args.target
        if target.startswith(("http://", "https://")):
            print("Downloading...", file=sys.stderr)
            result = client.post("/api/sounds", {"url": target, "name": args.name or "", "replace": args.replace},
                                 timeout=180)
        else:
            path = Path(target).expanduser()
            if not path.is_file():
                return _fail(f"no such file: {path}")
            result = client.put_file("/api/sounds/upload", path.read_bytes(), name=args.name or path.stem,
                                     filename=path.name, replace="1" if args.replace else "")
        sound = result["sound"]
        _out(as_json, result, f"Added sound {sound['name']}" + (f" ({sound['duration_s']:.0f}s)" if sound.get("duration_s") else ""))
        return 0
    if action in ("rm", "remove"):
        _out(as_json, client.post("/api/sounds/" + seg(args.target), {"delete": True}), f"Removed {args.target}")
        return 0
    if action == "default":
        _out(as_json, client.post("/api/sounds/" + seg(args.target), {"default": True}), f"Default sound: {args.target}")
        return 0
    if action == "test":
        result = client.post("/api/test", {"sound": args.target})
        _out(as_json, result, f"Playing {result['playing']} once (alarm sounds stop to cut it short)")
        return 0
    return _fail(f"unknown sounds action {action}")


def _config(client: Client, args: argparse.Namespace, as_json: bool) -> int:
    if args.key and args.value:
        raw = " ".join(args.value)
        default = settings_mod.DEFAULTS.get(args.key)
        try:
            value: Any = json.loads(raw) if isinstance(default, list) and raw.startswith("[") else raw
        except ValueError as exc:
            return _fail(f"{args.key}: not valid JSON ({exc})")
        # Written straight to settings.json (as the hermes user); the daemon re-reads it on change.
        try:
            current = settings_mod.save({args.key: value})
        except ValueError as exc:
            return _fail(str(exc))
        print(json.dumps({args.key: current[args.key]}) if as_json else f"{args.key} = {json.dumps(current[args.key])}")
        return 0
    try:
        current = client.get("/api/settings")["settings"]
    except DaemonDown:
        current = settings_mod.load()
    if args.key:
        if args.key not in current:
            return _fail(f"unknown setting {args.key}")
        print(json.dumps(current[args.key]) if not as_json else json.dumps({args.key: current[args.key]}))
        return 0
    if as_json:
        print(json.dumps(current, indent=2))
        return 0
    for key, value in current.items():
        if key == "debrief_prompt":
            value = value[:60] + "..."
        print(f"{key} = {json.dumps(value)}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
