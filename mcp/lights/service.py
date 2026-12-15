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
import logging
import unicodedata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Iterable, Optional

from . import openrgb, protocol
from .ble import BleSessions, mask_addresses

if TYPE_CHECKING:
    from .effects import EffectEngine

log = logging.getLogger("lights")
ADDRESS = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
WRITE_BUDGET = 14.0
OPENRGB_BUDGET = 3.0
ALL = "all"
# A failed BLE command is queued and retried in the background: first after
# RETRY_FIRST seconds, then RETRY_STEP more each time, capped at RETRY_CAP.
# It expires after the TTL so a light never changes long after the request.
RETRY_FIRST = 3.0
RETRY_STEP = 5.0
RETRY_CAP = 60.0
RETRY_TTL = 600.0
# BLE operations that are sent after an explicit power-on.
POWER_FIRST = frozenset({"color", "mode"})


def retry_delay(attempts: int) -> float:
    """Seconds until the next retry after ``attempts`` failed retries."""
    return min(RETRY_CAP, RETRY_FIRST + RETRY_STEP * attempts)


class LightsError(Exception):
    """A user-facing failure, safe to return in an MCP tool result."""


@dataclass(frozen=True)
class Device:
    address: str
    name: str
    protocol: str
    host: str = ""
    port: int = 0
    controller: str = ""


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


def parse_openrgb(raw: str) -> list[Device]:
    """Parse the optional OpenRGB controller list.

    Example: ``[{"host":"100.64.0.2","port":6742,"name":"PC case",
    "controller":"ASRock B360M IB-R1"}]``. The controller is optional; an empty
    value selects the first controller on that server.
    """
    if not raw.strip():
        return []
    try:
        rows = json.loads(raw)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise LightsError("lights.openrgb is not valid JSON") from exc
    if not isinstance(rows, list):
        raise LightsError("lights.openrgb must be a list")
    if len(rows) > 20:
        raise LightsError("at most 20 lights")
    seen: set[tuple[str, int, str]] = set()
    devices: list[Device] = []
    for row in rows:
        if not isinstance(row, dict):
            raise LightsError("invalid OpenRGB light entry")
        host = str(row.get("host", "")).strip()
        name = str(row.get("name", "")).strip()
        controller = str(row.get("controller", "")).strip()
        port = row.get("port", openrgb.DEFAULT_PORT)
        try:
            port = int(port)
        except (TypeError, ValueError) as exc:
            raise LightsError("invalid OpenRGB port") from exc
        if not host or len(host) > 255 or any(ch.isspace() for ch in host) or "://" in host:
            raise LightsError("invalid OpenRGB host")
        if not 1 <= port <= 65535:
            raise LightsError("invalid OpenRGB port")
        if not name or len(name) > 80:
            raise LightsError("invalid light name")
        if len(controller) > 200:
            raise LightsError("invalid OpenRGB controller")
        key = (host.casefold(), port, controller.casefold())
        if key in seen:
            raise LightsError("duplicate OpenRGB light")
        seen.add(key)
        address = f"{host}:{port}" + (f"/{controller}" if controller else "")
        devices.append(
            Device(
                address=address,
                name=name,
                protocol=openrgb.PROTOCOL_NAME,
                host=host,
                port=port,
                controller=controller,
            )
        )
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


@dataclass
class Pending:
    """The latest wanted state for one controller that did not answer."""

    ops: dict[str, str]
    queued_at: float
    next_try: float
    attempts: int = 0
    effect_ops: set[str] = field(default_factory=set)


def merge_op(ops: dict[str, str], operation: str, value: str) -> None:
    """Record ``operation`` as the newest wanted state, dropping what it overrides."""
    if operation == "power" and value == "off":
        ops.clear()
    ops.pop(operation, None)
    if operation == "color":
        ops.pop("mode", None)
    elif operation == "mode":
        ops.pop("color", None)
        ops.pop("brightness", None)
    ops[operation] = value


def settle_op(ops: dict[str, str], operation: str, value: str) -> None:
    """A delivered command supersedes the queued ones it overrides."""
    if operation == "power" and value == "off":
        ops.clear()
        return
    if ops.get(operation) == value or operation in ops:
        ops.pop(operation, None)
    if operation == "color":
        ops.pop("mode", None)
    elif operation == "mode":
        ops.pop("color", None)
        ops.pop("brightness", None)


class LightService:
    def __init__(
        self,
        devices: Iterable[Device],
        sessions: Optional[BleSessions] = None,
        retry_ttl: float = RETRY_TTL,
    ) -> None:
        self.devices = list(devices)
        self.retry_ttl = retry_ttl
        self._pending: dict[str, Pending] = {}
        self._retrying: set[str] = set()
        self.sessions = sessions or BleSessions()
        self._colors: dict[str, str] = {}
        # Whether each OpenRGB light answered its last command. BLE lights
        # report their link from the session instead.
        self._answered: dict[str, bool] = {}
        # One lock per controller covers the cached-colour read, packet build,
        # BLE write and cache update. Without it a concurrent brightness write
        # can encode against a stale colour and overwrite a just-completed
        # colour change.
        self._locks: dict[str, asyncio.Lock] = {}
        self._last = "No command sent yet."
        self.effects: Optional["EffectEngine"] = None

    def attach_effects(self, engine: "EffectEngine") -> None:
        self.effects = engine

    def _lock(self, address: str) -> asyncio.Lock:
        lock = self._locks.get(address)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[address] = lock
        return lock

    @classmethod
    def from_env(cls, raw: str, openrgb_raw: str = "") -> "LightService":
        devices = parse_devices(raw) + parse_openrgb(openrgb_raw)
        if len(devices) > 20:
            raise LightsError("at most 20 lights")
        return cls(devices)

    @property
    def status(self) -> str:
        return self._last

    def describe(self) -> str:
        if not self.devices:
            return "No lights configured."
        names = ", ".join(f"{d.name} ({d.protocol})" for d in self.devices)
        return f"{len(self.devices)} saved light(s): {names}. {self._last}"

    @staticmethod
    def _validate_value(operation: str, value: str) -> None:
        if operation == "power":
            if value not in protocol.POWER_VALUES:
                raise LightsError("invalid power value")
        elif operation == "color":
            try:
                openrgb.canonical_color(value)
            except openrgb.OpenRgbError as exc:
                raise LightsError(str(exc)) from exc
        elif operation == "brightness":
            try:
                percent = int(value)
            except (TypeError, ValueError) as exc:
                raise LightsError("invalid brightness value") from exc
            if percent < 0 or percent > 100:
                raise LightsError("invalid brightness value")
        elif operation == "mode":
            if value not in protocol.MODE_VALUES:
                raise LightsError("invalid mode value")
        else:
            raise LightsError(f"invalid {operation} value")

    def _openrgb_rgb(self, item: Device, operation: str, value: str) -> tuple[int, int, int]:
        if operation == "power":
            if value == "off":
                return 0, 0, 0
            self._colors.setdefault(item.address, "#ffffff")
            return openrgb.canonical_color(self._colors[item.address])
        if operation == "color":
            return openrgb.canonical_color(value)
        if operation == "brightness":
            colour = self._colors.get(item.address, "#ffffff")
            return openrgb.scale_color(openrgb.canonical_color(colour), int(value))
        raise LightsError("mode is not supported for OpenRGB lights")

    async def _write_one(
        self,
        item: Device,
        ops: list[tuple[str, str]],
        deadline: float,
        *,
        connect: bool = True,
        on_success: Optional[Callable[[Device], None]] = None,
    ) -> None:
        """Send commands in order to one BLE controller or raise.

        The lock is held for the whole sequence so another command cannot land
        between a power-on and the colour it was sent for.
        """
        # The budget also covers waiting for another command on the same
        # controller, not just the write itself.
        async with asyncio.timeout(max(0.001, deadline - time.monotonic())):
            async with self._lock(item.address):
                for operation, value in ops:
                    await self._write_locked(
                        item,
                        operation,
                        value,
                        deadline,
                        connect=connect,
                        on_success=on_success,
                    )

    async def _write_locked(
        self,
        item: Device,
        operation: str,
        value: str,
        deadline: float,
        *,
        connect: bool = True,
        on_success: Optional[Callable[[Device], None]] = None,
    ) -> None:
        """Send one command; the caller holds this controller's lock."""
        colour = self._colors.get(item.address, "") if operation == "brightness" else ""
        try:
            payload = protocol.encode(item.protocol, operation, value, colour)
        except ValueError as exc:
            raise LightsError(str(exc)) from exc
        await self.sessions.write(
            item.address,
            protocol.characteristic(item.protocol),
            payload,
            deadline=deadline,
            connect=connect,
        )
        if on_success is not None:
            on_success(item)
        if operation == "color":
            self._colors[item.address] = protocol.canonical_color(value)
        pending = self._pending.get(item.address)
        if pending is not None:
            settle_op(pending.ops, operation, value)
            pending.effect_ops &= set(pending.ops)
            if not pending.ops:
                self._pending.pop(item.address, None)

    def _queue(
        self, item: Device, operation: str, value: str, why: str, *, effect: bool = False
    ) -> str:
        if self.retry_ttl <= 0:
            return f"{item.name}: {why}"
        now = time.monotonic()
        pending = self._pending.get(item.address)
        if pending is None:
            pending = Pending(ops={}, queued_at=now, next_try=now + RETRY_FIRST)
            self._pending[item.address] = pending
        merge_op(pending.ops, operation, value)
        pending.effect_ops &= set(pending.ops)
        if effect:
            pending.effect_ops.add(operation)
        else:
            pending.effect_ops.discard(operation)
        # A new request restarts the TTL and the fast end of the schedule.
        pending.queued_at = now
        pending.attempts = 0
        pending.next_try = now + RETRY_FIRST
        return f"{item.name}: {why}; retrying"

    def clear_effect_pending(self) -> None:
        """Drop retry operations queued on behalf of effects, keeping user ones."""
        for address, pending in list(self._pending.items()):
            if not pending.effect_ops:
                continue
            for operation in list(pending.effect_ops):
                pending.ops.pop(operation, None)
            pending.effect_ops.clear()
            if not pending.ops:
                self._pending.pop(address, None)

    def link(self, item: Device) -> str:
        """``retrying``, ``ok``, ``offline`` or ``unknown`` for one light."""
        if item.address in self._pending:
            return "retrying"
        if item.protocol == openrgb.PROTOCOL_NAME:
            answered = self._answered.get(item.address)
            return "unknown" if answered is None else "ok" if answered else "offline"
        return "ok" if self.sessions.is_connected(item.address) else "offline"

    def pending_names(self) -> list[str]:
        return [d.name for d in self.devices if d.address in self._pending]

    async def _deliver(self, item: Device) -> None:
        pending = self._pending.get(item.address)
        if pending is None:
            return
        if await self.sessions.audio_playing():
            # Background retries yield to Bluetooth audio like the keepalive.
            pending.next_try = time.monotonic() + 1.0
            return
        deadline = time.monotonic() + WRITE_BUDGET
        try:
            await self._write_one(item, list(pending.ops.items()), deadline)
        except Exception as exc:  # noqa: BLE001 - retried on the schedule
            current = self._pending.get(item.address)
            if current is pending:
                pending.attempts += 1
                pending.next_try = time.monotonic() + retry_delay(pending.attempts)
                log.info(
                    "lights: retry %d for %s failed: %s; next in %.0fs",
                    pending.attempts,
                    item.name,
                    reason(exc),
                    retry_delay(pending.attempts),
                )
            return
        if self._pending.get(item.address) is pending and not pending.ops:
            self._pending.pop(item.address, None)
        log.info("lights: queued command delivered to %s", item.name)
        self._last = f"{item.name}: queued command delivered after retry"

    async def run_retries(self, tick: float = 0.5) -> None:
        """Deliver queued commands on the retry schedule until cancelled."""
        tasks: set[asyncio.Task] = set()
        try:
            while True:
                await asyncio.sleep(tick)
                if await self.sessions.audio_playing():
                    continue
                now = time.monotonic()
                for item in self.devices:
                    pending = self._pending.get(item.address)
                    if pending is None or item.address in self._retrying:
                        continue
                    if now - pending.queued_at > self.retry_ttl:
                        self._pending.pop(item.address, None)
                        log.info("lights: gave up on %s after %.0fs", item.name, self.retry_ttl)
                        self._last = f"{item.name}: gave up after {self.retry_ttl / 60:g} min"
                        continue
                    if now < pending.next_try:
                        continue
                    self._retrying.add(item.address)
                    task = asyncio.create_task(self._deliver(item))
                    tasks.add(task)
                    task.add_done_callback(lambda t, a=item.address: (tasks.discard(t), self._retrying.discard(a)))
        finally:
            for task in tasks:
                task.cancel()

    async def _apply_ble(
        self,
        chosen: list[Device],
        operation: str,
        value: str,
        deadline: float,
        *,
        queue: bool = True,
        on_success: Optional[Callable[[Device], None]] = None,
    ) -> tuple[int, list[str]]:
        # Each controller gets the whole budget in parallel: one slow connect
        # must not starve the lights after it in a group command.
        # A colour or mode is ignored by a controller that is off, and the
        # service cannot read the power state, so always switch it on first.
        ops = [("power", "on"), (operation, value)] if operation in POWER_FIRST else [(operation, value)]

        def fail(item: Device, why: str) -> str:
            if not queue:
                return f"{item.name}: {why}"
            text = f"{item.name}: {why}; retrying"
            for op, val in ops:
                text = self._queue(item, op, val, why)
            return text

        async def one(item: Device) -> Optional[str]:
            try:
                await self._write_one(item, ops, deadline, on_success=on_success)
            except LightsError:
                raise
            except TimeoutError:
                return fail(item, f"no answer within {WRITE_BUDGET:g}s")
            except Exception as exc:  # noqa: BLE001 - report the controller reason
                return fail(item, reason(exc))
            return None

        # Connects share one adapter and its lock is first come, first served:
        # start linked and reliable controllers first so a controller with a
        # failure streak does not hold the adapter while the others wait.
        order = sorted(
            chosen,
            key=lambda d: (not self.sessions.is_connected(d.address), self.sessions.failures(d.address)),
        )
        results = await asyncio.gather(*(one(item) for item in order))
        failures = [r for r in results if r]
        return len(chosen) - len(failures), failures

    async def _apply_openrgb(
        self,
        chosen: list[Device],
        operation: str,
        value: str,
        *,
        on_success: Optional[Callable[[Device], None]] = None,
    ) -> tuple[int, list[str]]:
        done = 0
        failures: list[str] = []
        try:
            async with asyncio.timeout(OPENRGB_BUDGET):
                for item in chosen:
                    async with self._lock(item.address):
                        try:
                            rgb = self._openrgb_rgb(item, operation, value)
                            async with openrgb.Client(
                                item.host,
                                item.port,
                                item.controller,
                                timeout=min(openrgb.DEFAULT_TIMEOUT, OPENRGB_BUDGET),
                            ) as client:
                                await client.set_color(rgb)
                        except Exception as exc:  # noqa: BLE001 - report the desktop reason
                            self._answered[item.address] = False
                            failures.append(f"{item.name}: {reason(exc)}")
                            continue
                        self._answered[item.address] = True
                        if operation == "color":
                            self._colors[item.address] = protocol.canonical_color(value)
                        done += 1
                        if on_success is not None:
                            on_success(item)
        except TimeoutError:
            failures.append(f"no answer within {OPENRGB_BUDGET:g}s")
        return done, failures

    def select_many(self, names: list[str]) -> list[Device]:
        chosen: list[Device] = []
        for name in names:
            for item in select(name, self.devices):
                if item not in chosen:
                    chosen.append(item)
        if not chosen:
            raise LightsError("no lights selected")
        return chosen

    async def apply(
        self,
        device: str,
        operation: str,
        value: str,
        *,
        user: bool = True,
        queue: bool = True,
        on_success: Optional[Callable[[Device], None]] = None,
    ) -> str:
        return await self.apply_to(
            select(device, self.devices),
            operation,
            value,
            user=user,
            queue=queue,
            on_success=on_success,
        )

    async def apply_to(
        self,
        chosen: list[Device],
        operation: str,
        value: str,
        *,
        user: bool = True,
        queue: bool = True,
        on_success: Optional[Callable[[Device], None]] = None,
    ) -> str:
        ble = [item for item in chosen if item.protocol != openrgb.PROTOCOL_NAME]
        desktop = [item for item in chosen if item.protocol == openrgb.PROTOCOL_NAME]
        if desktop and operation == "mode":
            raise LightsError("mode is not supported for OpenRGB lights")
        self._validate_value(operation, value)
        if ble:
            try:
                protocol.encode(ble[0].protocol, operation, value, "")
            except ValueError as exc:
                raise LightsError(str(exc)) from exc
        if user and self.effects is not None:
            # User commands win over alarms: cancel effects without restoring
            # and record what the user just asked for as the new baseline.
            self.effects.on_user_command(chosen, operation, value)

        deadline = time.monotonic() + WRITE_BUDGET
        tasks = []
        if ble:
            tasks.append(
                self._apply_ble(
                    ble,
                    operation,
                    value,
                    deadline,
                    queue=queue,
                    on_success=on_success,
                )
            )
        if desktop:
            tasks.append(self._apply_openrgb(desktop, operation, value, on_success=on_success))
        results = await asyncio.gather(*tasks)
        done = 0
        failures: list[str] = []
        for result in results:
            if isinstance(result, Exception):
                if isinstance(result, LightsError):
                    raise result
                failures.append(reason(result))
                continue
            count, reasons = result
            done += count
            failures.extend(reasons)
        if failures:
            detail = "; ".join(failures)
            self._last = f"{done} of {len(chosen)} answered; {detail}"[:300]
            if done == 0:
                if len(chosen) == 1:
                    timeout = next(
                        (failure for failure in failures if "no answer within" in failure),
                        None,
                    )
                    queued = (
                        " (retrying in the background)"
                        if queue and self._pending.get(chosen[0].address)
                        else ""
                    )
                    raise LightsError(
                        (f"no answer within {WRITE_BUDGET:g}s" if timeout else "the light did not answer") + queued
                    )
                raise LightsError("none of the lights answered")
        else:
            self._last = "Last command sent; physical state unverified"
        if len(chosen) > 1 and done < len(chosen):
            retrying = [d.name for d in chosen if queue and d.address in self._pending]
            tail = f" Retrying {', '.join(retrying)} in the background." if retrying else ""
            return f"Done for {done} of {len(chosen)} lights.{tail}"
        return "Light command sent."

    async def write_direct(
        self,
        chosen: list[Device],
        ops: list[tuple[str, str]],
        *,
        connect: bool = True,
        on_success: Optional[Callable[[Device], None]] = None,
    ) -> list[tuple[Device, Optional[str]]]:
        """Send raw operations without queueing retries or touching the baseline.

        Used by sunrise ramp start and steps: a failed step is reported to the
        caller and never enters the background retry queue, because the next
        wall-clock step supersedes it. Ramp steps pass ``connect=False`` so a
        dead link is dropped rather than reconnected every few seconds.
        """
        deadline = time.monotonic() + WRITE_BUDGET
        order = sorted(
            chosen,
            key=lambda d: (not self.sessions.is_connected(d.address), self.sessions.failures(d.address)),
        )

        async def one(item: Device) -> tuple[Device, Optional[str]]:
            try:
                await self._write_one(
                    item, ops, deadline, connect=connect, on_success=on_success
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reported to the caller per light
                return item, reason(exc)
            return item, None

        return await asyncio.gather(*(one(item) for item in order))


def reason(exc: BaseException) -> str:
    text = mask_addresses(str(exc).strip())
    if not text:
        text = exc.__class__.__name__
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return (lines[-1] if lines else text)[:140]
