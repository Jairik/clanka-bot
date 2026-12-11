"""Saved controller registry and the four local light operations.

The registry comes from private Compose configuration, not a database. It is
validated with the same rules as the legacy settings row (at most 20 devices,
canonical Bluetooth addresses, one of the two known protocols) so an existing
saved controller can be copied over unchanged.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Optional

from . import protocol
from .ble import BleSessions, mask_addresses

ADDRESS = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
WRITE_BUDGET = 14.0
ALL = "all"


class LightsError(Exception):
    """A user-facing failure, safe to return in an MCP tool result."""


@dataclass(frozen=True)
class Device:
    address: str
    name: str
    protocol: str


def parse_devices(raw: str) -> list[Device]:
    if not raw.strip():
        return []
    try:
        rows = json.loads(raw)
        # The legacy settings row stores the list as a JSON string, so a value
        # copied straight from assistant.db is encoded twice. Accept that once.
        if isinstance(rows, str):
            rows = json.loads(rows)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise LightsError("lights.devices is not valid JSON") from exc
    if not isinstance(rows, list):
        raise LightsError("lights.devices must be a list")
    if len(rows) > 20:
        raise LightsError("at most 20 lights")
    seen: set[str] = set()
    devices: list[Device] = []
    for row in rows:
        if not isinstance(row, dict):
            raise LightsError("invalid light entry")
        name = str(row.get("name", "")).strip()
        address = str(row.get("address", "")).strip()
        device_protocol = str(row.get("protocol", "")).strip()
        if not name or len(name) > 80:
            raise LightsError("invalid light name")
        if not ADDRESS.match(address) or address.lower() in seen:
            raise LightsError("invalid or duplicate address")
        if device_protocol not in protocol.PROTOCOLS:
            raise LightsError("invalid protocol")
        seen.add(address.lower())
        devices.append(Device(address=address, name=name, protocol=device_protocol))
    return devices


def normalize(value: str) -> str:
    text = unicodedata.normalize("NFKD", value).casefold()
    return "".join(ch for ch in text if ch.isalnum())


def select(device: str, devices: list[Device]) -> list[Device]:
    """Resolve a saved device by address, the all target, or a name.

    Exact addresses win. A spoken name is matched after case and punctuation
    normalisation; a unique substring is accepted so "desk" still finds "Desk
    Lamp". Nothing is guessed: an ambiguous or unknown name is an error.
    """
    device = device.strip()
    if not devices:
        raise LightsError("no saved lights; set LIGHTS_DEVICES")
    if not device or device.casefold() == ALL:
        return list(devices)
    for item in devices:
        if item.address.casefold() == device.casefold():
            return [item]
    want = normalize(device)
    exact = [d for d in devices if normalize(d.name) == want]
    if len(exact) == 1:
        return exact
    if len(exact) > 1:
        raise LightsError("device name is ambiguous")
    partial = [d for d in devices if want and want in normalize(d.name)]
    if len(partial) == 1:
        return partial
    if len(partial) > 1:
        raise LightsError("device name is ambiguous")
    raise LightsError("unknown light; use lights_list for saved names")


class LightService:
    def __init__(self, devices: Iterable[Device], sessions: Optional[BleSessions] = None) -> None:
        self.devices = list(devices)
        self.sessions = sessions or BleSessions()
        self._colors: dict[str, str] = {}
        # One lock per controller covers the cached-colour read, packet build,
        # BLE write and cache update. Without it a concurrent brightness write
        # can encode against a stale colour and overwrite a just-completed
        # colour change.
        self._locks: dict[str, asyncio.Lock] = {}
        self._last = "No command sent yet."

    def _lock(self, address: str) -> asyncio.Lock:
        lock = self._locks.get(address)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[address] = lock
        return lock

    @classmethod
    def from_env(cls, raw: str) -> "LightService":
        return cls(parse_devices(raw))

    def describe(self) -> str:
        if not self.devices:
            return "No lights configured."
        names = ", ".join(f"{d.name} ({d.protocol})" for d in self.devices)
        return f"{len(self.devices)} saved light(s): {names}. {self._last}"

    async def apply(self, device: str, operation: str, value: str) -> str:
        chosen = select(device, self.devices)
        done = 0
        failures: list[str] = []
        try:
            deadline = time.monotonic() + WRITE_BUDGET
            async with asyncio.timeout(WRITE_BUDGET):
                for item in chosen:
                    async with self._lock(item.address):
                        colour = self._colors.get(item.address, "") if operation == "brightness" else ""
                        try:
                            payload = protocol.encode(item.protocol, operation, value, colour)
                        except ValueError as exc:
                            raise LightsError(str(exc)) from exc
                        try:
                            await self.sessions.write(
                                item.address,
                                protocol.characteristic(item.protocol),
                                payload,
                                deadline=deadline,
                            )
                        except Exception as exc:  # noqa: BLE001 - report the controller reason
                            failures.append(f"{item.name}: {reason(exc)}")
                            continue
                        if operation == "color":
                            self._colors[item.address] = protocol.canonical_color(value)
                        done += 1
        except TimeoutError as exc:
            # Record the outcome so lights_list does not keep reporting the
            # previous success after a write that ran out of time.
            self._last = f"{done} of {len(chosen)} answered; no answer within {WRITE_BUDGET:g}s"
            raise LightsError(f"no answer within {WRITE_BUDGET:g}s") from exc
        if failures:
            detail = "; ".join(failures)
            self._last = f"{done} of {len(chosen)} answered; {detail}"[:300]
            if done == 0:
                if len(chosen) == 1:
                    raise LightsError("the light did not answer")
                raise LightsError("none of the lights answered")
        else:
            self._last = "Last command sent; physical state unverified"
        if len(chosen) > 1 and done < len(chosen):
            return f"Done for {done} of {len(chosen)} lights."
        return "Light command sent."


def reason(exc: BaseException) -> str:
    text = mask_addresses(str(exc).strip())
    if not text:
        text = exc.__class__.__name__
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return (lines[-1] if lines else text)[:140]
