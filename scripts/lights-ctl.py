#!/usr/bin/env python3
"""Pi-side JSON control for the saved BLE lights and their names.

This is the operator path used by ``scripts/lights-tui.py`` on another machine.
The TUI reaches it over SSH, so the bearer, BlueZ and the private Compose file
never leave the Pi. It is not an MCP tool and the model cannot call it.

    lights-ctl.py list
    lights-ctl.py set --operation power --value on [--device NAME]
    lights-ctl.py set --operation color --value '#ff0000' --device NAME
    lights-ctl.py rename --device OLD --name NEW
    lights-ctl.py presets
    lights-ctl.py preset --name NAME

Presets are the ones saved from the web page. They live in the service's
``lights-state`` volume and are read and applied through the page's loopback
API, so the page, this helper and the TUI share one list.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lights_env  # noqa: E402

ROOT = HERE.parent
ENV = ROOT / ".env"
sys.path.insert(0, str(ROOT / "mcp"))
from lights.service import (  # noqa: E402
    LightsError,
    normalize,
    parse_devices,
    parse_openrgb,
    select,
)

MCP_CLIENT = r"""
import json, os, urllib.error, urllib.request
tool = os.environ["LIGHTS_TOOL"]
arguments = json.loads(os.environ["LIGHTS_ARGS"])
token = os.environ.get("LIGHTS_MCP_TOKEN", "").strip()
if not token:
    print(json.dumps({"isError": True, "text": "lights service token is not configured"}))
    raise SystemExit(0)
request = urllib.request.Request(
    "http://127.0.0.1:8790/mcp",
    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments}}).encode(),
    {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
)
try:
    with urllib.request.urlopen(request, timeout=25) as response:
        payload = json.load(response)
except Exception as exc:
    print(json.dumps({"isError": True, "text": "lights service unavailable: " + type(exc).__name__ + ": " + str(exc)}))
    raise SystemExit(0)
result = payload.get("result") or {}
content = result.get("content") or [{"text": "unexpected response from lights service"}]
print(json.dumps({"isError": bool(result.get("isError")), "text": content[0].get("text", "")}))
"""


class CtlError(Exception):
    """A user-facing failure that the TUI can display."""


def one_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return (lines[-1] if lines else "")[:300]


def mcp_call(tool: str, arguments: dict) -> dict:
    command = [
        "docker",
        "compose",
        "exec",
        "-T",
        "-e",
        f"LIGHTS_TOOL={tool}",
        "-e",
        f"LIGHTS_ARGS={json.dumps(arguments, separators=(',', ':'))}",
        "lights",
        "python",
        "-",
    ]
    try:
        proc = subprocess.run(
            command,
            cwd=ROOT,
            input=MCP_CLIENT,
            text=True,
            capture_output=True,
            timeout=40,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CtlError("lights service timed out") from exc
    if proc.returncode != 0:
        raise CtlError(one_line(proc.stderr) or "lights service is not running")
    line = one_line(proc.stdout)
    try:
        reply = json.loads(line)
    except json.JSONDecodeError as exc:
        raise CtlError("unexpected response from lights service") from exc
    if not isinstance(reply, dict) or "text" not in reply:
        raise CtlError("unexpected response from lights service")
    return reply


def load_registry() -> tuple[list[dict], list[dict], list]:
    ble_rows = lights_env.read_devices(ENV)
    openrgb_rows = lights_env.read_openrgb(ENV)
    devices = parse_devices(json.dumps(ble_rows))
    if openrgb_rows:
        devices += parse_openrgb(json.dumps(openrgb_rows))
    if len(devices) > 20:
        raise CtlError("at most 20 lights")
    return ble_rows, openrgb_rows, devices


def list_devices() -> tuple[dict, int]:
    _, _, devices = load_registry()
    saved = [{"name": device.name, "protocol": device.protocol} for device in devices]
    last = ""
    error = None
    try:
        reply = mcp_call("lights_list", {})
        last = reply["text"]
        if reply["isError"]:
            error = last
    except CtlError as exc:
        error = str(exc)
    return {"ok": True, "devices": saved, "last": last, "error": error}, 0


def set_light(args: argparse.Namespace) -> tuple[dict, int]:
    reply = mcp_call(
        "lights_set",
        {"device": args.device or "", "operation": args.operation, "value": args.value},
    )
    ok = not reply["isError"]
    return {"ok": ok, "message": reply["text"]}, 0 if ok else 1


def running_image_tag() -> str | None:
    """Return the running lights image suffix, so a reload keeps that build.

    ``docker compose up`` without the deploy's ``CLANKA_TAG_LIGHTS`` falls back
    to ``dev``. A rename must not silently downgrade the service to an older
    image, so capture the tag that is actually running.
    """
    try:
        container = subprocess.run(
            ["docker", "compose", "ps", "-q", "lights"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        container_id = container.stdout.strip()
        if container.returncode != 0 or not container_id:
            return None
        image = subprocess.run(
            ["docker", "inspect", "-f", "{{.Config.Image}}", container_id],
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    if image.returncode != 0:
        return None
    name = image.stdout.strip()
    prefix = "clanka/lights:"
    return name[len(prefix) :] if name.startswith(prefix) else None


def reload_lights() -> None:
    command = [
        "docker",
        "compose",
        "--profile",
        "lights",
        "up",
        "-d",
        "--no-build",
        "--force-recreate",
        "--wait",
        "--wait-timeout",
        "60",
        "lights",
    ]
    env = os.environ.copy()
    tag = running_image_tag()
    if tag:
        env["CLANKA_TAG_LIGHTS"] = tag
    try:
        proc = subprocess.run(
            command,
            cwd=ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=90,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CtlError("lights reload timed out") from exc
    if proc.returncode != 0:
        raise CtlError(one_line(proc.stderr) or "lights reload failed")


def wait_for_name(name: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    last = "no response"
    while time.monotonic() < deadline:
        try:
            reply = mcp_call("lights_list", {})
            last = reply["text"]
            if not reply["isError"] and name in last:
                return
        except CtlError as exc:
            last = str(exc)
        time.sleep(0.5)
    raise CtlError(f"service did not report {name!r}: {last[:160]}")


def restore_env(backup: Path) -> None:
    shutil.copy2(backup, ENV)
    os.chmod(ENV, 0o600)
    try:
        reload_lights()
    except CtlError:
        # The file is already back; a later deploy can still recover the
        # container if this second reload fails.
        pass


def rename_light(args: argparse.Namespace) -> tuple[dict, int]:
    ble_rows, openrgb_rows, devices = load_registry()
    matches = select(args.device, devices)
    if len(matches) != 1:
        raise CtlError("select exactly one saved light to rename")
    target = matches[0]
    name = args.name.strip()
    if not name or len(name) > 80:
        raise CtlError("light name must be 1-80 characters")
    if any(not char.isprintable() for char in name):
        raise CtlError("light name must be printable")
    wanted = normalize(name)
    if any(
        device.address.casefold() != target.address.casefold()
        and normalize(device.name) == wanted
        for device in devices
    ):
        raise CtlError("another saved light already has that name")

    if target.protocol == "openrgb":
        rows = openrgb_rows
        key = lights_env.OPENRGB_KEY
        pattern = lights_env.OPENRGB_ASSIGNMENT

        def matches_row(row: dict) -> bool:
            return (
                str(row.get("host", "")).strip().casefold() == target.host.casefold()
                and int(row.get("port", 6742)) == target.port
                and str(row.get("controller", "")).strip().casefold()
                == target.controller.casefold()
            )

        def validate() -> None:
            parse_openrgb(json.dumps(rows))
    else:
        rows = ble_rows
        key = lights_env.KEY
        pattern = lights_env.ASSIGNMENT

        def matches_row(row: dict) -> bool:
            return str(row.get("address", "")).strip().casefold() == target.address.casefold()

        def validate() -> None:
            parse_devices(json.dumps(rows))

    for row in rows:
        if matches_row(row):
            row["name"] = name
            break
    validate()
    combined = parse_devices(json.dumps(ble_rows))
    if openrgb_rows:
        combined += parse_openrgb(json.dumps(openrgb_rows))
    if len(combined) > 20:
        raise CtlError("at most 20 lights")

    saved_backup = lights_env.backup(ENV)
    lights_env.write_assignment(ENV, lights_env.assignment(rows, key), pattern)
    try:
        reload_lights()
        wait_for_name(name)
    except CtlError as exc:
        # Put the private file back so it never claims a name the running
        # service does not have, then reload the old registry.
        restore_env(saved_backup)
        raise CtlError(f"{exc}; restored {ENV.name}; backup: {saved_backup.name}") from exc
    return {
        "ok": True,
        "message": f"Renamed {target.name} to {name}.",
        "devices": [
            {"name": device.name, "protocol": device.protocol}
            for device in parse_devices(json.dumps(ble_rows))
        ]
        + (
            [
                {"name": device.name, "protocol": device.protocol}
                for device in parse_openrgb(json.dumps(openrgb_rows))
            ]
            if openrgb_rows
            else []
        ),
    }, 0


def web_call(path: str, body: object | None = None) -> dict:
    """Call the lights web API on the Pi's loopback (published by Compose)."""
    port = os.environ.get("CLANKA_LIGHTS_WEB_PORT", "").strip() or "8791"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            reply = json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            reply = json.load(exc)
        except (json.JSONDecodeError, ValueError):
            reply = {}
        raise CtlError(str(reply.get("error") or f"lights web API returned {exc.code}")) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise CtlError(f"lights web API unavailable: {exc}") from exc
    if not isinstance(reply, dict):
        raise CtlError("unexpected response from lights web API")
    return reply


def list_presets() -> tuple[dict, int]:
    reply = web_call("/api/lights")
    if not reply.get("presetsEnabled"):
        raise CtlError("presets are not enabled on the lights service")
    return {"ok": True, "presets": reply.get("presets") or []}, 0


def apply_preset(args: argparse.Namespace) -> tuple[dict, int]:
    reply = web_call("/api/preset", {"name": args.name})
    if reply.get("ok"):
        return {"ok": True, "message": reply.get("text", "Preset sent.")}, 0
    return {"ok": False, "error": reply.get("text") or "preset failed"}, 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lights-ctl",
        description="Pi-side JSON control for the saved BLE lights. Called by lights-tui over SSH.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="print saved lights and the last service result as JSON")

    setter = sub.add_parser("set", help="send one operation to one saved light or all")
    setter.add_argument("--device", default="", help="saved name or address; omit for all")
    setter.add_argument("--operation", required=True, choices=("power", "color", "brightness", "mode"))
    setter.add_argument("--value", required=True)

    rename = sub.add_parser("rename", help="rename one saved light and reload the service")
    rename.add_argument("--device", required=True, help="current saved name or address")
    rename.add_argument("--name", required=True)

    sub.add_parser("presets", help="print the presets saved from the web page as JSON")
    preset = sub.add_parser("preset", help="apply one saved preset to its lights")
    preset.add_argument("--name", required=True, help="preset name, exactly as saved")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "list":
            result, code = list_devices()
        elif args.command == "set":
            result, code = set_light(args)
        elif args.command == "presets":
            result, code = list_presets()
        elif args.command == "preset":
            result, code = apply_preset(args)
        else:
            result, code = rename_light(args)
    except (CtlError, LightsError, ValueError, OSError) as exc:
        result, code = {"ok": False, "error": str(exc)}, 1
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
