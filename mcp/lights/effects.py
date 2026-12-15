"""Alarm effects: sunrise ramps, scenes and baseline restore.

The alarm daemon talks to the lights service over the bearer-protected HTTP
routes in ``mcp.py``. An effect is stored per owner in a small stack; the most
recently changed owner is active. A single asyncio task drives the active
effect: sunrise ramps interpolate a warm palette from the wall clock, scenes
apply once through the normal command path. User commands cancel every effect
without restoring and become the persisted baseline.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional

from . import presets as preset_lib
from . import protocol
from .ble import mask_addresses
from .presets import PresetStore
from .service import LightService, LightsError, reason
from .service import select as select_lights

log = logging.getLogger("lights")

OWNER = re.compile(r"[a-z0-9][a-z0-9._:-]{0,63}")
COLOR = re.compile(r"#[0-9a-fA-F]{6}")
MODES = list(protocol.MODE_VALUES)
STEP_SECONDS = 5.0
PUT_WAIT_SECONDS = 3.0
AUDIO_STEP_SECONDS = 30.0
# A light that missed an effect write (its link was down) is caught up once the
# keepalive brings the link back: polled, never by connecting from here, and
# given up after CATCH_UP_SECONDS or when the effect changes.
CATCH_UP_POLL_SECONDS = 2.0
CATCH_UP_SECONDS = 600.0
SUNRISE_END = "#ffd6a0"
SUNRISE_STOPS: tuple[tuple[float, tuple[int, int, int]], ...] = (
    (0.0, (0x1A, 0x02, 0x00)),
    (0.25, (0x5A, 0x0C, 0x00)),
    (0.5, (0xC8, 0x3C, 0x00)),
    (0.75, (0xFF, 0x8C, 0x28)),
    (1.0, (0xFF, 0xD6, 0xA0)),
)


class EffectsError(Exception):
    """Bad effects input; the HTTP layer reports it as 400."""


def sunrise_color(progress: float) -> str:
    """Interpolate the sunrise palette at ``progress`` clamped to 0..1."""
    try:
        value = float(progress)
    except (TypeError, ValueError):
        value = 0.0
    if not math.isfinite(value):
        value = 0.0
    value = max(0.0, min(1.0, value))
    for index in range(len(SUNRISE_STOPS) - 1):
        start_at, start_rgb = SUNRISE_STOPS[index]
        end_at, end_rgb = SUNRISE_STOPS[index + 1]
        if value <= end_at:
            if end_at <= start_at:
                fraction = 0.0
            else:
                fraction = (value - start_at) / (end_at - start_at)
            rgb = tuple(
                round(start_rgb[channel] + (end_rgb[channel] - start_rgb[channel]) * fraction)
                for channel in range(3)
            )
            return "#{:02x}{:02x}{:02x}".format(*rgb)
    return SUNRISE_END


def _is_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (TypeError, OverflowError):
        return False


def _clean_state(raw: object) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    state: dict = {}
    power = raw.get("power")
    if power in protocol.POWER_VALUES:
        state["power"] = power
    color = raw.get("color")
    if isinstance(color, str):
        try:
            state["color"] = protocol.canonical_color(color)
        except ValueError:
            pass
    if "brightness" in raw:
        brightness = raw["brightness"]
        if not isinstance(brightness, bool):
            try:
                level = int(brightness)
            except (TypeError, ValueError):
                level = -1
            if 0 <= level <= 100:
                state["brightness"] = level
    mode = raw.get("mode")
    if mode in protocol.MODE_VALUES:
        state["mode"] = mode
    if state.get("power") == "off":
        return {"power": "off"}
    return state or None


class BaselineStore:
    """Last user-set state per light, persisted in baseline.json when configured."""

    def __init__(self, path: Optional[Path]) -> None:
        self.path = Path(path) if path is not None else None
        self._states: dict[str, dict] = self._load()

    def __bool__(self) -> bool:
        return bool(self._states)

    def _load(self) -> dict[str, dict]:
        if self.path is None or not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            log.warning("lights: ignoring baseline (%s)", type(exc).__name__)
            return {}
        if not isinstance(raw, dict):
            log.warning("lights: ignoring baseline (not an object)")
            return {}
        states: dict[str, dict] = {}
        for address, item in raw.items():
            state = _clean_state(item)
            if isinstance(address, str) and state:
                states[address] = state
        return states

    def snapshot(self) -> dict[str, dict]:
        return {address: dict(state) for address, state in self._states.items()}

    def get(self, address: str) -> Optional[dict]:
        state = self._states.get(address)
        return dict(state) if state is not None else None

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._states, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("lights: could not save baseline: %s", mask_addresses(str(exc)))

    def record(self, devices: list, operation: str, value: str) -> None:
        if operation == "power":
            clean: object = value
        elif operation == "color":
            clean = protocol.canonical_color(value)
        elif operation == "brightness":
            clean = int(value)
        else:
            clean = value
        for item in devices:
            state = dict(self._states.get(item.address, {}))
            if operation == "power":
                if value == "off":
                    state = {"power": "off"}
                else:
                    state["power"] = "on"
            elif operation == "color":
                if state.get("power") == "off":
                    state.pop("power", None)
                state["color"] = str(clean)
                state.pop("mode", None)
            elif operation == "brightness":
                if state.get("power") != "off":
                    state["brightness"] = int(clean)
            elif operation == "mode":
                if state.get("power") == "off":
                    state.pop("power", None)
                state.pop("color", None)
                state.pop("brightness", None)
                state["mode"] = str(clean)
            self._states[item.address] = state
        self._save()


def baseline_operations(state: Optional[dict]) -> list[tuple[str, str]]:
    """Commands that restore one baseline state; unknown lights switch off."""
    if not state or state.get("power") == "off":
        return [("power", "off")]
    if "mode" in state:
        # The normal command path switches the light on before a mode.
        return [("mode", str(state["mode"]))]
    if "color" in state:
        commands = [("color", str(state["color"]))]
        if "brightness" in state:
            commands.append(("brightness", str(state["brightness"])))
        return commands
    commands = [("power", "on")]
    if "brightness" in state:
        commands.append(("brightness", str(state["brightness"])))
    return commands


def powered(ops: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """``ops`` with the power-on the normal command path adds before a colour or mode."""
    if ops and ops[0][0] in ("color", "mode"):
        return [("power", "on"), *ops]
    return ops


class EffectEngine:
    def __init__(
        self,
        service: LightService,
        presets: Optional[PresetStore] = None,
        baseline_path: Optional[Path] = None,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.service = service
        self.presets = presets or PresetStore(None)
        self.baseline = BaselineStore(baseline_path)
        self._clock = clock
        self._sleep = sleep
        self._specs: dict[str, dict] = {}
        self._stack: list[str] = []
        self._task: Optional[asyncio.Task] = None
        self._restore_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        # Incremented by every state mutation so work started by an older
        # mutation can tell that it has been superseded.
        self.generation = 0
        # Lights an effect changed since the stack was last empty. A restore only
        # touches these, so an alarm never switches off a light it never lit.
        self._touched: set[str] = set()
        self._catch_ups: set[asyncio.Task] = set()
        service.attach_effects(self)

    # -- stack inspection -------------------------------------------------

    @property
    def active(self) -> Optional[str]:
        return self._stack[-1] if self._stack else None

    def snapshot(self) -> dict:
        return {
            "effects": [
                {"owner": owner, **self._specs[owner]} for owner in self._stack if owner in self._specs
            ],
            "active": self.active,
            "presets": [preset["name"] for preset in self.presets.load()],
            "modes": list(MODES),
            "baseline_known": bool(self.baseline),
        }

    # -- validation -------------------------------------------------------

    def _find_preset(self, name: str) -> Optional[dict]:
        return next((preset for preset in self.presets.load() if preset["name"] == name), None)

    def _validate_after(self, value: object) -> str:
        if value is None:
            return "baseline"
        if not isinstance(value, str):
            raise EffectsError("invalid after value")
        if value in ("baseline", "keep"):
            return value
        if value.startswith("preset:"):
            name = value[len("preset:") :]
            if not name or self._find_preset(name) is None:
                raise EffectsError("unknown preset")
            return value
        raise EffectsError("invalid after value")

    def _validate_scene(self, value: object) -> str:
        if not isinstance(value, str):
            raise EffectsError("invalid scene")
        if value in MODES or value == "sunrise-end":
            return value
        if COLOR.fullmatch(value):
            return value.lower()
        if value.startswith("preset:"):
            name = value[len("preset:") :]
            if not name or self._find_preset(name) is None:
                raise EffectsError("unknown preset")
            return value
        raise EffectsError("invalid scene")

    def _validate_spec(self, body: object) -> dict:
        if not isinstance(body, dict):
            raise EffectsError("invalid request")
        kind = body.get("kind")
        if kind == "sunrise":
            if set(body) - {"kind", "start", "end", "after"}:
                raise EffectsError("invalid sunrise spec")
            start, end = body.get("start"), body.get("end")
            if not _is_number(start) or not _is_number(end):
                raise EffectsError("start and end must be numbers")
            duration = end - start
            if duration < 60 or duration > 7200:
                raise EffectsError("sunrise duration must be 60-7200 seconds")
            return {
                "kind": "sunrise",
                "start": start,
                "end": end,
                "after": self._validate_after(body.get("after")),
            }
        if kind == "scene":
            if set(body) - {"kind", "scene", "after"}:
                raise EffectsError("invalid scene spec")
            return {
                "kind": "scene",
                "scene": self._validate_scene(body.get("scene")),
                "after": self._validate_after(body.get("after")),
            }
        raise EffectsError("kind must be sunrise or scene")

    # -- mutations --------------------------------------------------------

    def _start_driver(self, owner: str, spec: dict) -> asyncio.Future:
        loop = asyncio.get_running_loop()
        ready: asyncio.Future = loop.create_future()
        task = loop.create_task(self._driver(owner, spec, ready))
        self._task = task
        task.add_done_callback(lambda t, r=ready: self._task_done(t, r))
        return ready

    def _task_done(self, task: asyncio.Task, ready: Optional[asyncio.Future] = None) -> None:
        if self._task is task:
            self._task = None
        if not task.cancelled():
            with contextlib.suppress(Exception):
                task.exception()
        if ready is not None and not ready.done():
            ready.set_result("Effect cancelled." if task.cancelled() else "Effect failed.")

    def _cancel_tasks_sync(self) -> list[asyncio.Task]:
        """Cancel the driver and any restore without awaiting them."""
        tasks: list[asyncio.Task] = []
        for attr in ("_task", "_restore_task"):
            task = getattr(self, attr)
            setattr(self, attr, None)
            if task is not None and not task.done():
                task.cancel()
                tasks.append(task)
        for task in list(self._catch_ups):
            if not task.done():
                task.cancel()
                tasks.append(task)
        return tasks

    async def _wait_tasks(self, tasks: list[asyncio.Task]) -> None:
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _wait_ready(self, ready: asyncio.Future, generation: int, fallback: str) -> str:
        try:
            # A slow controller must not hold the caller (alarmd) for the whole
            # write budget; the driver or restore keeps going after this returns.
            text = await asyncio.wait_for(asyncio.shield(ready), PUT_WAIT_SECONDS)
        except TimeoutError:
            text = fallback
        if self.generation != generation:
            return "Effect cancelled."
        return text

    def _is_active(self, owner: str, spec: dict) -> bool:
        return self._stack[-1:] == [owner] and self._specs.get(owner) is spec

    async def put(self, owner: str, body: object) -> dict:
        if not isinstance(owner, str) or OWNER.fullmatch(owner) is None:
            raise EffectsError("invalid owner")
        spec = self._validate_spec(body)
        async with self._lock:
            if self._specs.get(owner) == spec:
                return {"ok": True, "changed": False}
            self.generation += 1
            generation = self.generation
            if owner in self._stack:
                self._stack.remove(owner)
            self._stack.append(owner)
            self._specs[owner] = spec
            self.service.clear_effect_pending()
            old_tasks = self._cancel_tasks_sync()
        await self._wait_tasks(old_tasks)
        if self.generation != generation:
            return {"ok": True, "changed": True, "text": "Effect cancelled."}
        async with self._lock:
            if self.generation != generation:
                return {"ok": True, "changed": True, "text": "Effect cancelled."}
            ready = self._start_driver(owner, spec)
        text = await self._wait_ready(ready, generation, "Effect started.")
        return {"ok": True, "changed": True, "text": text}

    async def delete(self, owner: str, restore: Optional[str] = None) -> dict:
        if not isinstance(owner, str) or OWNER.fullmatch(owner) is None:
            raise EffectsError("invalid owner")
        explicit = None if restore is None else self._validate_after(restore)
        async with self._lock:
            if owner not in self._specs:
                return {"ok": True, "changed": False}
            was_active = self._stack[-1] == owner
            spec = self._specs.pop(owner)
            self._stack.remove(owner)
            if not was_active:
                # Nothing on the lights changes, so an in-flight PUT of the
                # active effect must not see a new generation.
                return {"ok": True, "changed": True, "text": "Effect removed."}
            self.generation += 1
            generation = self.generation
            self.service.clear_effect_pending()
            old_tasks = self._cancel_tasks_sync()
            new_owner = self._stack[-1] if self._stack else None
            new_spec = self._specs[new_owner] if new_owner is not None else None
            restore_kind: Optional[str] = None
            restore_payload: object = None
            target: Optional[str] = None
            if new_owner is None:
                target = explicit if explicit is not None else spec.get("after", "baseline")
                if target != "baseline":
                    self._touched.clear()
                if target == "baseline":
                    restore_kind = "baseline"
                    restore_payload = set(self._touched)
                    self._touched.clear()
                elif target.startswith("preset:"):
                    name = target[len("preset:") :]
                    preset = self._find_preset(name)
                    if preset is None:
                        log.warning("lights: restore preset is missing")
                        restore_kind = "missing"
                    else:
                        restore_kind = "preset"
                        restore_payload = preset
        await self._wait_tasks(old_tasks)
        if self.generation != generation:
            return {"ok": True, "changed": True, "text": "Effect cancelled."}
        if new_owner is not None:
            async with self._lock:
                if self.generation != generation:
                    return {"ok": True, "changed": True, "text": "Effect cancelled."}
                ready = self._start_driver(new_owner, new_spec)
            text = await self._wait_ready(ready, generation, "Effect started.")
            return {"ok": True, "changed": True, "text": text}
        if target == "keep":
            return {"ok": True, "changed": True, "text": "Lights kept."}
        if restore_kind == "missing":
            return {"ok": True, "changed": True, "text": "Restore preset is missing."}
        async with self._lock:
            if self.generation != generation:
                return {"ok": True, "changed": True, "text": "Effect cancelled."}
            ready = self._start_restore(generation, restore_kind, restore_payload)
        text = await self._wait_ready(ready, generation, "Restoring.")
        return {"ok": True, "changed": True, "text": text}

    def on_user_command(self, devices: list, operation: str, value: str) -> None:
        """A user command cancels every effect without restoring and is the new baseline."""
        self.baseline.record(devices, operation, value)
        self.generation += 1
        self._specs.clear()
        self._stack.clear()
        self._touched.clear()
        self._cancel_tasks_sync()
        self.service.clear_effect_pending()

    async def close(self) -> None:
        self.generation += 1
        tasks = self._cancel_tasks_sync()
        for task in list(self._catch_ups):
            task.cancel()
            tasks.append(task)
        await self._wait_tasks(tasks)

    # -- driver -----------------------------------------------------------

    async def _driver(self, owner: str, spec: dict, ready: asyncio.Future) -> None:
        try:
            if not self._is_active(owner, spec):
                if not ready.done():
                    ready.set_result("Effect cancelled.")
                return
            if spec["kind"] == "scene":
                complete: set[str] = set()
                text = await self._apply_scene(spec["scene"], complete)
                if not ready.done():
                    ready.set_result(text)
                # A light counts as done only when every command of the scene
                # reached it; a light that only got its power-on is caught up.
                missed = {
                    address: ops
                    for address, ops in self._scene_ops(spec["scene"]).items()
                    if address not in complete
                }
                await self._catch_up(missed, lambda: self._is_active(owner, spec))
                return
            await self._run_sunrise(owner, spec, ready)
        except asyncio.CancelledError:
            if not ready.done():
                ready.set_result("Effect cancelled.")
            raise
        except Exception as exc:  # noqa: BLE001 - effect tasks never crash the service
            message = reason(exc)
            log.warning(
                "lights: effect %s failed: %s", mask_addresses(str(owner)), message
            )
            if not ready.done():
                ready.set_result(f"Effect failed: {message}")

    def _scene_ops(self, scene: str) -> dict[str, list[tuple[str, str]]]:
        """Per-light commands a scene sends (power first), for catching up a missed light."""
        if scene.startswith("preset:"):
            preset = self._find_preset(scene[len("preset:") :]) or {"lights": {}}
            out: dict[str, list[tuple[str, str]]] = {}
            for light, setting in preset["lights"].items():
                ops = preset_lib.steps(setting)
                if ops and ops[0] != ("power", "off"):
                    ops = [("power", "on"), *ops]
                with contextlib.suppress(LightsError):
                    for item in select_lights(light, self.service.devices):
                        if item.protocol in protocol.PROTOCOLS:
                            out[item.address] = list(ops)
            return out
        if scene in MODES:
            ops = [("power", "on"), ("mode", scene)]
        elif scene == "sunrise-end":
            ops = [("power", "on"), ("color", SUNRISE_END), ("brightness", "100")]
        else:
            ops = [("power", "on"), ("color", scene)]
        return {item.address: list(ops) for item in self._ble()}

    def _ble(self) -> list:
        return [item for item in self.service.devices if item.protocol in protocol.PROTOCOLS]

    async def _apply_scene(self, scene: str, complete: set[str]) -> str:
        """Send a scene: one write sequence per BLE light (connecting on demand once).

        BLE lights get exactly the per-light commands of ``_scene_ops``, so the
        first attempt and any catch-up send the same thing; ``complete`` collects
        the lights that took every command. A preset's non-BLE lights (OpenRGB)
        go through the normal preset path. Nothing is queued for retry.
        """
        service = self.service
        ops_by_address = self._scene_ops(scene)
        devices = {item.address: item for item in service.devices}
        text_parts: list[str] = []
        if scene.startswith("preset:"):
            preset = self._find_preset(scene[len("preset:") :])
            if preset is None:
                raise LightsError("unknown preset")
            others = {}
            for light, setting in preset["lights"].items():
                with contextlib.suppress(LightsError):
                    chosen = select_lights(light, service.devices)
                    if any(item.protocol not in protocol.PROTOCOLS for item in chosen):
                        others[light] = setting
            if others:
                _ok, text = await preset_lib.apply(
                    service,
                    {"name": preset["name"], "lights": others},
                    user=False,
                    queue=False,
                    on_success=lambda item: self._touched.add(item.address),
                )
                text_parts.append(text)
        if not ops_by_address:
            return text_parts[0] if text_parts else "No BLE lights configured."

        async def one(address: str, ops: list) -> bool:
            item = devices.get(address)
            if item is None:
                return False
            results = await service.write_direct(
                [item], ops, on_success=lambda d: self._touched.add(d.address)
            )
            return bool(results) and results[0][1] is None

        addresses = list(ops_by_address)
        oks = await asyncio.gather(*(one(a, ops_by_address[a]) for a in addresses))
        complete.update(a for a, ok in zip(addresses, oks) if ok)
        done = sum(1 for ok in oks if ok)
        if done == len(addresses):
            text_parts.insert(0, "Scene sent.")
        else:
            text_parts.insert(0, f"Scene sent to {done} of {len(addresses)} lights; catching up the rest.")
        return " ".join(text_parts)

    async def _run_sunrise(self, owner: str, spec: dict, ready: asyncio.Future) -> None:
        service = self.service
        devices = self._ble()
        start, end = spec["start"], spec["end"]
        span = float(end - start)
        last_colors: dict[str, str] = {}

        def progress() -> float:
            value = (self._clock() - start) / span
            return max(0.0, min(1.0, value))

        first = sunrise_color(progress())
        text = await self._ramp_start(devices, first, last_colors)
        if not ready.done():
            ready.set_result(text)
        if not devices:
            return
        last_step = self._clock()
        while True:
            if not self._is_active(owner, spec):
                return
            if progress() >= 1.0:
                await self._ramp_step(devices, SUNRISE_END, last_colors)
                missed = {
                    item.address: [("power", "on"), ("color", SUNRISE_END), ("brightness", "100")]
                    for item in devices
                    if last_colors.get(item.address) != SUNRISE_END
                }
                await self._catch_up(missed, lambda: self._is_active(owner, spec))
                return
            delay = AUDIO_STEP_SECONDS if await service.sessions.audio_playing() else STEP_SECONDS
            await self._sleep(delay)
            if not self._is_active(owner, spec):
                return
            if await service.sessions.audio_playing():
                elapsed = self._clock() - last_step
                if elapsed < AUDIO_STEP_SECONDS:
                    await self._sleep(AUDIO_STEP_SECONDS - elapsed)
            if not self._is_active(owner, spec):
                return
            last_step = self._clock()
            await self._ramp_step(devices, sunrise_color(progress()), last_colors)

    async def _ramp_start(self, devices: list, color: str, last_colors: dict[str, str]) -> str:
        if not devices:
            return "No BLE lights configured."
        ops = [("power", "on"), ("color", color), ("brightness", "100")]
        results = await self.service.write_direct(
            devices, ops, on_success=lambda item: self._touched.add(item.address)
        )
        failures = 0
        for item, error in results:
            if error is None:
                last_colors[item.address] = color
            else:
                failures += 1
                log.warning(
                    "lights: sunrise start for %s failed: %s",
                    mask_addresses(item.name),
                    mask_addresses(error),
                )
        if failures:
            return f"Sunrise ramp started; {failures} light(s) failed."
        return "Sunrise ramp started."

    async def _ramp_step(self, devices: list, color: str, last_colors: dict[str, str]) -> None:
        # Steps go only to warm links: a light whose link dropped is left to the
        # keepalive instead of forcing a connect every few seconds (the radio
        # also carries the speaker). It catches up on the next step once linked.
        targets = [
            item
            for item in devices
            if last_colors.get(item.address) != color and self.service.sessions.is_connected(item.address)
        ]
        if not targets:
            return
        # A light that missed the ramp start (its link was down) gets the full
        # start, power and brightness included, the first time it is linked.
        fresh = [item for item in targets if item.address not in last_colors]
        steady = [item for item in targets if item.address in last_colors]

        async def send(items: list, ops: list) -> list:
            if not items:
                return []
            return await self.service.write_direct(
                items, ops, connect=False, on_success=lambda item: self._touched.add(item.address)
            )

        results = [
            *await send(steady, [("color", color)]),
            *await send(fresh, [("power", "on"), ("color", color), ("brightness", "100")]),
        ]
        for item, error in results:
            if error is None:
                last_colors[item.address] = color
            else:
                log.warning(
                    "lights: sunrise step for %s failed: %s",
                    mask_addresses(item.name),
                    mask_addresses(error),
                )

    # -- catch-up ---------------------------------------------------------

    async def _catch_up(self, pending: dict, valid: Callable[[], bool]) -> None:
        """Deliver each light's missed ``ops`` once its link is live again.

        ``pending`` maps address -> ops (or a callable returning the ops to send
        now, so a sunrise sends its current colour). Writes use ``connect=False``:
        the keepalive owns reconnects and pauses them while the speaker plays, so
        a missed light catches up without adding radio traffic.
        """
        deadline = self._clock() + CATCH_UP_SECONDS
        devices = {item.address: item for item in self.service.devices}
        while pending and valid() and self._clock() < deadline:
            await self._sleep(CATCH_UP_POLL_SECONDS)
            if not valid() or self._clock() >= deadline:
                return
            for address in [a for a in pending if self.service.sessions.is_connected(a)]:
                if not valid():
                    return
                item = devices.get(address)
                ops = pending[address]
                ops = ops() if callable(ops) else ops
                if item is None or not ops:
                    pending.pop(address, None)
                    continue
                results = await self.service.write_direct(
                    [item],
                    ops,
                    connect=False,
                    on_success=lambda d: valid() and self._touched.add(d.address),
                )
                if not valid():
                    return
                if results and results[0][1] is None:
                    pending.pop(address, None)
                    log.info("lights: %s caught up with the effect", mask_addresses(item.name))

    # -- restore ----------------------------------------------------------

    def _start_restore(self, generation: int, kind: str, payload: object) -> asyncio.Future:
        loop = asyncio.get_running_loop()
        ready: asyncio.Future = loop.create_future()
        task = loop.create_task(self._restore_runner(generation, kind, payload, ready))
        self._restore_task = task
        task.add_done_callback(lambda t, r=ready: self._restore_done(t, r))
        return ready

    def _restore_done(self, task: asyncio.Task, ready: Optional[asyncio.Future] = None) -> None:
        if self._restore_task is task:
            self._restore_task = None
        if not task.cancelled():
            with contextlib.suppress(Exception):
                task.exception()
        if ready is not None and not ready.done():
            ready.set_result("Effect cancelled." if task.cancelled() else "Effect failed.")

    async def _restore_runner(
        self, generation: int, kind: str, payload: object, ready: asyncio.Future
    ) -> None:
        try:
            if self.generation != generation:
                text = "Effect cancelled."
            elif kind == "baseline":
                text = await self._restore_baseline(generation, payload)
            else:
                _ok, text = await preset_lib.apply(
                    self.service,
                    payload,
                    user=False,
                    queue=False,
                    check=lambda: self.generation == generation,
                )
            if not ready.done():
                ready.set_result(text)
        except asyncio.CancelledError:
            if not ready.done():
                ready.set_result("Effect cancelled.")
            raise
        except Exception as exc:  # noqa: BLE001 - effect tasks never crash the service
            message = reason(exc)
            log.warning("lights: effect restore failed: %s", mask_addresses(message))
            if not ready.done():
                ready.set_result(f"Restore failed: {message}")

    async def restore_baseline(self) -> str:
        generation = self.generation
        touched, self._touched = self._touched, set()
        return await self._restore_baseline(generation, touched)

    async def _restore_baseline(self, generation: int, touched: set[str]) -> str:
        devices = [item for item in self.service.devices if item.address in touched]
        if not devices:
            return "Nothing to restore."

        async def one(item) -> Optional[str]:
            if self.generation != generation:
                return None
            state = self.baseline.get(item.address)
            for operation, value in baseline_operations(state):
                if self.generation != generation:
                    return None
                try:
                    await self.service.apply_to(
                        [item], operation, value, user=False, queue=False
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - restore is best effort per light
                    message = reason(exc)
                    log.warning(
                        "lights: baseline restore for %s failed: %s",
                        mask_addresses(item.name),
                        message,
                    )
                    return f"{item.name}: {message}"
                if self.generation != generation:
                    return None
            return None

        results = await asyncio.gather(*(one(item) for item in devices))
        failures = [result for result in results if result]
        if failures:
            missed = {
                item.address: powered(baseline_operations(self.baseline.get(item.address)))
                for item, result in zip(devices, results)
                if result and item.protocol in protocol.PROTOCOLS
            }
            text = f"Baseline restored for {len(devices) - len(failures)} of {len(devices)} lights."
            task = asyncio.get_running_loop().create_task(
                self._catch_up(missed, lambda: self.generation == generation)
            )
            # Held so it is not garbage-collected; a new generation ends it at its next poll.
            self._catch_ups.add(task)
            task.add_done_callback(self._catch_ups.discard)
            return text
        return "Baseline restored."
