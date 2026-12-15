#!/usr/bin/env python3
"""Terminal UI for the saved Clanka lights.

Runs on the desktop and talks to the Pi over SSH; the Pi-side helper owns the
bearer, BlueZ and the private Compose file. No token or Bluetooth access is
needed on this machine.

    python3 scripts/lights-tui.py
    python3 scripts/lights-tui.py --host rbpi@pi.tail9fc2ef.ts.net

Keys: o on, x off, c color, b brightness, m mode (BLE only), p preset,
n rename, a target all, r refresh, q quit.
"""

from __future__ import annotations

import argparse
import curses
import json
import shlex
import subprocess
import sys
from pathlib import Path

DEFAULT_HOST = "rbpi@pi.tail9fc2ef.ts.net"
DEFAULT_DIR = "/home/rbpi/clanka-bot"
PALETTE = [
    ("red", "#ff0000"),
    ("orange", "#ff8000"),
    ("yellow", "#ffff00"),
    ("green", "#00ff00"),
    ("cyan", "#00ffff"),
    ("blue", "#0000ff"),
    ("purple", "#8000ff"),
    ("pink", "#ff00aa"),
    ("white", "#ffffff"),
    ("warm", "#ffa94d"),
]
MODES = [("rainbow", "rainbow"), ("pulse", "pulse"), ("strobe", "strobe")]


class RemoteError(Exception):
    pass


def remote_argv(host: str, directory: str, args: list[str], local: bool, ssh: str) -> list[str]:
    if local:
        return [sys.executable, str(Path(__file__).with_name("lights-ctl.py")), *args]
    command = (
        "cd "
        + shlex.quote(directory)
        + " && python3 scripts/lights-ctl.py "
        + " ".join(shlex.quote(arg) for arg in args)
    )
    base = shlex.split(ssh) or ["ssh"]
    if base[0] == "tailscale":
        return [*base, host, command]
    return [*base, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, command]


def parse_reply(stdout: str) -> dict:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise RemoteError("the Pi returned no output")
    try:
        reply = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        raise RemoteError("the Pi returned an unexpected response") from exc
    if not isinstance(reply, dict):
        raise RemoteError("the Pi returned an unexpected response")
    return reply


class Remote:
    def __init__(
        self,
        host: str,
        directory: str,
        local: bool = False,
        ssh: str = "ssh",
        timeout: float = 90.0,
    ) -> None:
        self.host = host
        self.directory = directory
        self.local = local
        self.ssh = ssh
        self.timeout = timeout

    def call(self, *args: str) -> dict:
        argv = remote_argv(self.host, self.directory, list(args), self.local, self.ssh)
        try:
            proc = subprocess.run(
                argv,
                text=True,
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RemoteError("the Pi did not answer in time") from exc
        except OSError as exc:
            raise RemoteError(str(exc)) from exc
        try:
            reply = parse_reply(proc.stdout)
        except RemoteError:
            reason = (proc.stderr or proc.stdout).strip().splitlines()
            raise RemoteError(reason[-1][:200] if reason else "the Pi returned no output") from None
        if proc.returncode != 0 and reply.get("ok") is not False:
            raise RemoteError(reply.get("error") or "the Pi command failed")
        return reply

    def list(self) -> dict:
        return self.call("list")

    def set(self, device: str, operation: str, value: str) -> dict:
        args = ["set", "--operation", operation, "--value", value]
        if device:
            args += ["--device", device]
        return self.call(*args)

    def rename(self, device: str, name: str) -> dict:
        return self.call("rename", "--device", device, "--name", name)

    def presets(self) -> dict:
        return self.call("presets")

    def preset(self, name: str) -> dict:
        return self.call("preset", "--name", name)


class App:
    def __init__(self, remote: Remote) -> None:
        self.remote = remote
        self.devices: list[dict] = []
        self.index = 0
        self.target_all = False
        self.status = "Loading..."
        self.header = "Clanka lights"

    def selected(self) -> dict | None:
        if not self.devices:
            return None
        return self.devices[min(self.index, len(self.devices) - 1)]

    def target(self) -> str:
        if self.target_all:
            return ""
        item = self.selected()
        return item["name"] if item else ""

    def refresh(self) -> None:
        try:
            reply = self.remote.list()
        except RemoteError as exc:
            self.status = str(exc)
            return
        if reply.get("error"):
            self.status = str(reply["error"])
        self.devices = list(reply.get("devices") or [])
        if self.devices:
            self.index = min(self.index, len(self.devices) - 1)
        else:
            self.index = 0
        last = reply.get("last")
        if last and not reply.get("error"):
            self.status = str(last)
        elif not self.devices and not reply.get("error"):
            self.status = "No lights are configured on the Pi."

    def apply(self, operation: str, value: str) -> None:
        item = self.selected()
        if not item and not self.target_all:
            self.status = "No saved lights."
            return
        try:
            reply = self.remote.set(self.target(), operation, value)
        except RemoteError as exc:
            self.status = str(exc)
            return
        if reply.get("ok"):
            self.status = str(reply.get("message") or "Command sent.")
        else:
            self.status = str(reply.get("error") or "Command failed.")

    def preset(self, stdscr: "curses.window") -> None:
        try:
            reply = self.remote.presets()
        except RemoteError as exc:
            self.status = str(exc)
            return
        names = [str(p.get("name", "")) for p in reply.get("presets") or []]
        if not reply.get("ok") or not names:
            self.status = str(reply.get("error") or "No presets saved; add one on the web page.")
            return
        name = self.choose(stdscr, "Preset", [(n, n) for n in names[:10]])
        if not name or name == "hex":
            self.status = "Preset cancelled."
            return
        self.status = f"Applying {name}..."
        self.draw(stdscr)
        try:
            reply = self.remote.preset(name)
        except RemoteError as exc:
            self.status = str(exc)
            return
        self.status = str(reply.get("message") or reply.get("error") or "Preset sent.")

    def rename(self, stdscr: "curses.window") -> None:
        item = self.selected()
        if not item:
            self.status = "No saved lights."
            return
        name = self.prompt(stdscr, f"New name for {item['name']}: ")
        if not name:
            self.status = "Rename cancelled."
            return
        try:
            reply = self.remote.rename(item["name"], name)
        except RemoteError as exc:
            self.status = str(exc)
            return
        if reply.get("ok"):
            self.status = str(reply.get("message") or "Renamed.")
            self.refresh()
        else:
            self.status = str(reply.get("error") or "Rename failed.")

    def prompt(self, stdscr: "curses.window", label: str) -> str:
        height, width = stdscr.getmaxyx()
        row = max(0, height - 2)
        stdscr.move(row, 0)
        stdscr.clrtoeol()
        stdscr.addnstr(row, 0, label, max(1, width - 1))
        stdscr.refresh()
        curses.echo()
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            raw = stdscr.getstr(row, min(len(label), max(0, width - 2)), 80)
            return raw.decode("utf-8", "replace").strip()
        except (curses.error, KeyboardInterrupt):
            return ""
        finally:
            curses.noecho()
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    def choose(self, stdscr: "curses.window", label: str, choices: list[tuple[str, str]]) -> str | None:
        height, width = stdscr.getmaxyx()
        text = f"{label}: " + "  ".join(
            f"{'0' if index == 9 else index + 1} {name}"
            for index, (name, _) in enumerate(choices)
        )
        if label == "Color":
            text += "  h hex"
        stdscr.move(max(0, height - 2), 0)
        stdscr.clrtoeol()
        stdscr.addnstr(max(0, height - 2), 0, text, max(1, width - 1))
        stdscr.refresh()
        key = stdscr.getch()
        if ord("1") <= key < ord("1") + min(len(choices), 9):
            return choices[key - ord("1")][1]
        if key == ord("0") and len(choices) >= 10:
            return choices[9][1]
        if key in (ord("h"), ord("H")):
            return "hex"
        return None

    def draw(self, stdscr: "curses.window") -> None:
        height, width = stdscr.getmaxyx()
        stdscr.erase()
        header = f"{self.header}  |  {len(self.devices)} saved  |  {'ALL' if self.target_all else 'selected'}"
        stdscr.addnstr(0, 0, header, max(1, width - 1), curses.A_BOLD)
        stdscr.addnstr(1, 0, "-" * max(1, width - 1), max(1, width - 1))
        visible = max(1, height - 5)
        start = max(0, min(self.index - visible + 1, max(0, len(self.devices) - visible)))
        for row, item in enumerate(self.devices[start : start + visible], start=2):
            position = start + (row - 2)
            marker = ">" if position == self.index else " "
            protocol = item.get("protocol", "?")
            line = f"{marker} {item.get('name', '?'):<28} {protocol:<8}"
            attr = curses.A_REVERSE if position == self.index else curses.A_NORMAL
            stdscr.addnstr(row, 0, line, max(1, width - 1), attr)
        footer = "o on  x off  c color  b brightness  m mode  p preset  n rename  a all  r refresh  q quit"
        stdscr.addnstr(max(0, height - 3), 0, footer, max(1, width - 1), curses.A_DIM)
        stdscr.addnstr(max(0, height - 2), 0, self.status, max(1, width - 1))
        stdscr.refresh()

    def run(self, stdscr: "curses.window") -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.keypad(True)
        try:
            curses.start_color()
            curses.use_default_colors()
        except curses.error:
            pass
        self.refresh()
        while True:
            self.draw(stdscr)
            key = stdscr.getch()
            if key in (ord("q"), ord("Q")):
                return
            if key in (curses.KEY_UP, ord("k")):
                if self.devices:
                    self.index = (self.index - 1) % len(self.devices)
            elif key in (curses.KEY_DOWN, ord("j")):
                if self.devices:
                    self.index = (self.index + 1) % len(self.devices)
            elif key in (ord("a"), ord("A")):
                self.target_all = not self.target_all
                self.status = "Target: all lights" if self.target_all else "Target: selected light"
            elif key in (ord("r"), ord("R")):
                self.refresh()
            elif key in (ord("o"), ord("O")):
                self.apply("power", "on")
            elif key in (ord("x"), ord("X")):
                self.apply("power", "off")
            elif key in (ord("c"), ord("C")):
                value = self.choose(stdscr, "Color", PALETTE)
                if value == "hex":
                    value = self.prompt(stdscr, "Color #rrggbb: ")
                    if value and not value.startswith("#"):
                        value = "#" + value
                if value:
                    self.apply("color", value)
                else:
                    self.status = "Color cancelled."
            elif key in (ord("b"), ord("B")):
                value = self.prompt(stdscr, "Brightness 0-100: ")
                if value:
                    self.apply("brightness", value)
                else:
                    self.status = "Brightness cancelled."
            elif key in (ord("m"), ord("M")):
                item = self.selected()
                if item and item.get("protocol") == "openrgb":
                    self.status = "Modes are BLE-only; use color/brightness for OpenRGB."
                else:
                    value = self.choose(stdscr, "Mode", MODES)
                    if value and value != "hex":
                        self.apply("mode", value)
                    else:
                        self.status = "Mode cancelled."
            elif key in (ord("p"), ord("P")):
                self.preset(stdscr)
            elif key in (ord("n"), ord("N")):
                self.rename(stdscr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lights-tui",
        description="Terminal UI for the saved Clanka lights, over SSH to the Pi.",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"SSH destination (default {DEFAULT_HOST})")
    parser.add_argument("--dir", default=DEFAULT_DIR, help=f"Pi checkout (default {DEFAULT_DIR})")
    parser.add_argument(
        "--ssh",
        default="ssh",
        help='ssh transport command, for example ssh or "tailscale ssh"',
    )
    parser.add_argument("--local", action="store_true", help="run the helper on this machine (Pi only)")
    parser.add_argument("--check", action="store_true", help="print the saved list as JSON and exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    remote = Remote(args.host, args.dir, local=args.local, ssh=args.ssh)
    if args.check:
        try:
            print(json.dumps(remote.list(), indent=2))
        except RemoteError as exc:
            print(f"lights-tui: {exc}", file=sys.stderr)
            return 1
        return 0
    try:
        curses.wrapper(App(remote).run)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
