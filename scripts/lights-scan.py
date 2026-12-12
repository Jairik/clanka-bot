#!/usr/bin/env python3
"""Bounded, operator-only BLE scan for the saved lights registry.

This is not an MCP tool and the model cannot call it. It scans for a few
seconds, prints every nearby advertiser with a name-based protocol hint, and
only after an explicit device selection, an explicit protocol for each chosen
device and a final confirmation emits the CLANKA_LIGHTS_DEVICES line for the
private Compose .env. A name hint is not proof; unknown means choose by trial.

Run it on the Pi through the existing lights image, so Bleak, BlueZ and the
host UID match the service:

    docker compose --profile lights run --rm \\
      -v "$PWD/scripts/lights-scan.py:/scan.py:ro" \\
      --entrypoint python lights /scan.py

On a development box with Bleak installed and host BlueZ access:

    python3 scripts/lights-scan.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SECONDS = 8.0
MIN_SECONDS = 1.0
MAX_SECONDS = 30.0
# The scanner's own timeout should fire first. This is only a backstop for a
# backend that accepts the call and then stops answering.
SCAN_GRACE = 5.0
KEY = "CLANKA_LIGHTS_DEVICES"
PROTOCOLS = ("lotus", "happy")
LOTUS_HINTS = ("elk", "bledom", "lotus")
HAPPY_HINTS = ("happy", "triones", "ledble")
# Same shape as lights.service.ADDRESS. The service stays authoritative; this
# copy is used to reject platform identifiers (for example macOS UUIDs) before
# asking the operator to confirm a device that cannot be saved.
MAC = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?CLANKA_LIGHTS_DEVICES\s*=")

CONTAINER_HINT = """\
On the Pi run it through the existing lights container:
  docker compose --profile lights run --rm \\
    -v "$PWD/scripts/lights-scan.py:/scan.py:ro" \\
    --entrypoint python lights /scan.py
"""


@dataclass(frozen=True)
class Found:
    address: str
    name: str
    rssi: int | None

    @property
    def suggestion(self) -> str:
        return suggest(self.name)


def suggest(name: str) -> str:
    """Return a name-based hint, never a detected protocol."""
    text = (name or "").casefold()
    if any(hint in text for hint in LOTUS_HINTS):
        return "lotus"
    if any(hint in text for hint in HAPPY_HINTS):
        return "happy"
    return "unknown"


def canonical_address(value: str) -> str:
    text = (value or "").strip()
    return text.upper() if MAC.match(text) else text


def normalize(found) -> list[Found]:
    """Turn Bleak's return_adv mapping or a plain device list into rows."""
    if not found:
        return []
    items: Iterable = found.items() if isinstance(found, dict) else ((None, d) for d in found)
    merged: dict[str, Found] = {}
    for key, item in items:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            device, advertisement = item
        else:
            device, advertisement = item, None
        address = canonical_address(getattr(device, "address", "") or (key or ""))
        name = (
            getattr(advertisement, "local_name", None)
            or getattr(device, "name", None)
            or address
        ).strip() or address
        # Advertisements are untrusted and may contain terminal control codes.
        name = "".join(c for c in name if c.isprintable()).strip() or address
        rssi = getattr(advertisement, "rssi", None)
        if rssi is None:
            rssi = getattr(device, "rssi", None)
        existing = merged.get(address.casefold())
        if existing is not None:
            if _strength(rssi) > _strength(existing.rssi):
                merged[address.casefold()] = Found(address, name or existing.name, rssi)
            continue
        merged[address.casefold()] = Found(address, name, rssi)
    return sorted(merged.values(), key=lambda row: (-_strength(row.rssi), row.name.casefold(), row.address))


def _strength(rssi: int | None) -> int:
    return rssi if rssi is not None else -999


async def scan(seconds: float, discover: Callable | None = None) -> list[Found]:
    """Discover once for at most ``seconds`` plus a small cleanup grace."""
    if discover is None:
        from bleak import BleakScanner  # imported only for a real scan

        discover = BleakScanner.discover
    try:
        found = await asyncio.wait_for(
            discover(timeout=seconds, return_adv=True),
            timeout=seconds + SCAN_GRACE,
        )
    except TimeoutError as exc:
        raise RuntimeError(f"scan did not finish within {seconds + SCAN_GRACE:g}s") from exc
    return normalize(found)


def format_results(rows: list[Found]) -> str:
    if not rows:
        return "No Bluetooth devices found. Close the vendor phone app and try again."
    header = ("#", "NAME", "ADDRESS", "RSSI", "SUGGESTED")
    table = [header]
    for number, row in enumerate(rows, 1):
        rssi = "-" if row.rssi is None else str(row.rssi)
        table.append((str(number), row.name, row.address, rssi, row.suggestion))
    widths = [max(len(line[i]) for line in table) for i in range(len(header))]
    lines = [
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(line)).rstrip()
        for line in table
    ]
    lines.append("")
    lines.append("SUGGESTED is a guess from the advertised name, not proof; unknown means choose by trial.")
    return "\n".join(lines)


def parse_selection(text: str, count: int) -> list[int]:
    """Return zero-based indexes for numbers like ``1,3``. Blank means none."""
    parts = [part for part in re.split(r"[,\s]+", text.strip()) if part]
    picked: list[int] = []
    seen: set[int] = set()
    for part in parts:
        if not part.isdigit():
            raise ValueError(f"select numbers from 1 to {count}")
        number = int(part)
        if number < 1 or number > count:
            raise ValueError(f"select numbers from 1 to {count}")
        if number not in seen:
            seen.add(number)
            picked.append(number - 1)
    return picked


def confirmed(answer: str) -> bool:
    return answer.strip().casefold() in {"y", "yes"}


def assignment(devices: list[dict]) -> str:
    """One Compose-safe line: single-quoted JSON, no literal single quote.

    Compose interpolates unquoted and double-quoted .env values but not single
    quoted ones, so a literal ``$`` in a name survives. JSON is single-line and
    every ``'`` is written as ``\\u0027`` so it cannot close the quote.
    """
    payload = json.dumps(devices, separators=(",", ":"), ensure_ascii=True)
    payload = payload.replace("'", "\\u0027")
    return f"{KEY}='{payload}'"


def write_assignment(path: Path, line: str) -> None:
    """Replace the last CLANKA_LIGHTS_DEVICES line, or append one.

    Every other line is preserved. A new file is mode 0600; an existing file
    keeps its mode. The write is atomic within the destination directory.
    """
    path = Path(path).expanduser()
    try:
        original = path.read_text(encoding="utf-8")
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        original = ""
        mode = 0o600
    lines = original.splitlines()
    index = None
    for position, existing in enumerate(lines):
        if ASSIGNMENT.match(existing):
            index = position
    if index is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(line)
    else:
        lines[index] = line
    text = "\n".join(lines) + "\n"

    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as draft:
        try:
            draft.write(text)
            draft.flush()
            os.chmod(draft.name, mode)
            os.replace(draft.name, path)
        finally:
            Path(draft.name).unlink(missing_ok=True)


def schema():
    """Load the service's validator so this CLI cannot drift from it."""
    repository = Path(__file__).resolve().parent.parent
    for base in (repository / "mcp", Path("/app")):
        if (base / "lights" / "service.py").is_file():
            if str(base) not in sys.path:
                sys.path.insert(0, str(base))
            break
    else:
        raise RuntimeError("lights service package not found; run from the repository or the lights container")
    from lights.service import parse_devices

    return parse_devices


def bounded_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("seconds must be a number") from exc
    if not MIN_SECONDS <= seconds <= MAX_SECONDS:
        raise argparse.ArgumentTypeError(
            f"scan must be {MIN_SECONDS:g}-{MAX_SECONDS:g} seconds"
        )
    return seconds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lights-scan",
        description=(
            "Operator-only bounded BLE scan. It never selects a device or protocol for you. "
            "The lights MCP service has no scan tool."
        ),
        epilog=CONTAINER_HINT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--seconds",
        type=bounded_seconds,
        default=DEFAULT_SECONDS,
        metavar="N",
        help=f"scan duration in seconds, {MIN_SECONDS:g}-{MAX_SECONDS:g} (default {DEFAULT_SECONDS:g})",
    )
    parser.add_argument(
        "--scan-only",
        action="store_true",
        help="print the table and exit without selecting or saving",
    )
    parser.add_argument(
        "--save-to",
        metavar="FILE",
        help="after confirmation, replace CLANKA_LIGHTS_DEVICES in FILE (for example .env)",
    )
    parser.add_argument("--confirm", action="store_true", help="allow writing --save-to after review")
    return parser


def main(
    argv: list[str] | None = None,
    discover: Callable | None = None,
    read: Callable[[str], str] | None = None,
    emit: Callable[[str], None] | None = None,
) -> int:
    read = read or input
    emit = emit or print
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.save_to and not args.confirm:
        parser.error("--save-to requires --confirm")

    try:
        rows = asyncio.run(scan(args.seconds, discover))
    except Exception as exc:  # noqa: BLE001 - the operator needs the backend reason
        emit(f"Scan failed: {exc}. Check BlueZ D-Bus access or run it through the lights container.")
        return 1

    emit(format_results(rows))
    if not rows:
        return 1
    if args.scan_only:
        return 0

    emit("")
    emit("Select one or more devices by number; blank cancels.")
    chosen: list[int] | None = None
    while chosen is None:
        try:
            answer = read("Selection: ")
        except EOFError:
            emit("Cancelled.")
            return 0
        try:
            indexes = parse_selection(answer, len(rows))
        except ValueError as exc:
            emit(str(exc))
            continue
        if not indexes:
            emit("Cancelled.")
            return 0
        chosen = indexes

    devices: list[dict] = []
    for index in chosen:
        row = rows[index]
        protocol: str | None = None
        while protocol is None:
            try:
                answer = read(
                    f"Protocol for {row.name} (lotus/happy, suggested {row.suggestion}): "
                )
            except EOFError:
                emit("Cancelled.")
                return 0
            value = answer.strip().casefold()
            if value in PROTOCOLS:
                protocol = value
            elif not value or value in {"q", "quit", "cancel"}:
                emit("Cancelled.")
                return 0
            else:
                emit("Type lotus or happy; blank cancels.")
        devices.append({"address": row.address, "name": row.name, "protocol": protocol})

    for device in devices:
        if not MAC.match(device["address"]):
            emit(
                f"Cannot save: {device['address']} is not a Bluetooth MAC address "
                "(AA:BB:CC:DD:EE:FF). Scan from the Pi or the lights container on Linux."
            )
            return 1

    payload = json.dumps(devices, separators=(",", ":"), ensure_ascii=True)
    try:
        parse_devices = schema()
        parse_devices(payload)
    except Exception as exc:  # noqa: BLE001 - validation must fail closed
        message = str(exc) or exc.__class__.__name__
        emit(f"Cannot save: {message}.")
        return 1

    summary = ", ".join(f"{device['name']} ({device['protocol']})" for device in devices)
    emit("")
    emit(f"Selected: {summary}")
    action = f"write {args.save_to}" if args.save_to else "print the Compose line"
    try:
        answer = read(f"Save CLANKA_LIGHTS_DEVICES ({action})? [y/N]: ")
    except EOFError:
        answer = ""
    if not confirmed(answer):
        emit("Not saved.")
        return 0

    line = assignment(devices)
    if args.save_to:
        try:
            write_assignment(Path(args.save_to), line)
        except (OSError, UnicodeError) as exc:
            emit(f"Cannot write {args.save_to}: {exc}")
            return 1
        emit(f"Updated {args.save_to}. Run scripts/deploy.sh to reload the saved controllers.")
    else:
        emit("")
        emit(line)
        emit("")
        emit("Paste this over CLANKA_LIGHTS_DEVICES in the private Compose .env, then run scripts/deploy.sh.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
