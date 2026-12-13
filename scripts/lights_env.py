#!/usr/bin/env python3
"""Shared private-Compose helpers for the lights operator CLIs.

The lights MCP service reads ``CLANKA_LIGHTS_DEVICES`` once at startup. The scan
and control CLIs are the only writers, so the Compose-safe quoting, atomic
replacement and schema check live here rather than in either caller.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

KEY = "CLANKA_LIGHTS_DEVICES"
OPENRGB_KEY = "CLANKA_LIGHTS_OPENRGB_DEVICES"
ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?" + KEY + r"\s*=")
OPENRGB_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?" + OPENRGB_KEY + r"\s*=")


def assignment(devices: list[dict], key: str = KEY) -> str:
    """One Compose-safe line: single-quoted JSON, no literal single quote.

    Compose interpolates unquoted and double-quoted .env values but not single
    quoted ones, so a literal ``$`` in a name survives. JSON is single-line and
    every ``'`` is written as ``\\u0027`` so it cannot close the quote.
    """
    payload = json.dumps(devices, separators=(",", ":"), ensure_ascii=True)
    payload = payload.replace("'", "\\u0027")
    return f"{key}='{payload}'"


def write_assignment(path: Path, line: str, pattern: re.Pattern[str] = ASSIGNMENT) -> None:
    """Replace the last matching assignment line, or append one.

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
        if pattern.match(existing):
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


def read_rows(path: Path, key: str = KEY, pattern: re.Pattern[str] = ASSIGNMENT) -> list[dict]:
    """Read one saved-device assignment from the private Compose file.

    The service accepts one legacy double encoding (a JSON string containing a
    JSON array), so the operator path accepts it too. Nothing is printed here:
    callers decide what is safe to show.
    """
    path = Path(path).expanduser()
    text = path.read_text(encoding="utf-8")
    matches = [line for line in text.splitlines() if pattern.match(line)]
    if not matches:
        raise ValueError(f"{key} is not set in {path.name}")
    raw = matches[-1].split("=", 1)[1].strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        raw = raw[1:-1]
    try:
        rows = json.loads(raw)
        if isinstance(rows, str):
            rows = json.loads(rows)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{key} is not valid JSON") from exc
    if not isinstance(rows, list):
        raise ValueError(f"{key} must be a list")
    return rows


def read_devices(path: Path) -> list[dict]:
    return read_rows(path, KEY, ASSIGNMENT)


def read_openrgb(path: Path) -> list[dict]:
    """Read the optional OpenRGB assignment; an absent key means no devices."""
    try:
        return read_rows(path, OPENRGB_KEY, OPENRGB_ASSIGNMENT)
    except ValueError as exc:
        if f"{OPENRGB_KEY} is not set" in str(exc):
            return []
        raise


def backup(path: Path) -> Path:
    """Copy the private file beside itself, keep its mode, and return the copy."""
    path = Path(path).expanduser()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = path.with_name(f"{path.name}.bak-{stamp}")
    suffix = 1
    while target.exists():
        target = path.with_name(f"{path.name}.bak-{stamp}-{suffix}")
        suffix += 1
    target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(target, path.stat().st_mode & 0o777)
    return target


def schema():
    """Load the service's validator so the CLIs cannot drift from it."""
    repository = Path(__file__).resolve().parent.parent
    for base in (repository / "mcp", Path("/app")):
        if (base / "lights" / "service.py").is_file():
            if str(base) not in sys.path:
                sys.path.insert(0, str(base))
            break
    else:
        raise RuntimeError(
            "lights service package not found; run from the repository or the lights container"
        )
    from lights.service import parse_devices

    return parse_devices
