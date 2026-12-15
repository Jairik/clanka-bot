"""Saved scenes for the web page: one setting per light, applied together.

A preset is ``{"name": str, "lights": {light name: setting}}`` where a setting
is ``{"power": "off"}``, ``{"color": "#rrggbb", "brightness": 0-100}`` or
``{"mode": "rainbow"|"pulse"|"strobe"}``. Lights left out are not touched.
The list lives in one JSON file in the service's state volume.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Optional

from . import protocol
from .service import LightService, LightsError, select

MAX_PRESETS = 30
COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def validate(raw: object) -> list[dict]:
    if not isinstance(raw, list) or len(raw) > MAX_PRESETS:
        raise LightsError(f"presets must be a list of at most {MAX_PRESETS}")
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise LightsError("invalid preset")
        name = item.get("name")
        lights = item.get("lights")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
            raise LightsError("preset name must be 1-40 characters")
        name = name.strip()
        if name.casefold() in seen:
            raise LightsError(f"duplicate preset name: {name}")
        seen.add(name.casefold())
        if not isinstance(lights, dict) or not lights or len(lights) > 20:
            raise LightsError(f"{name}: choose at least one light")
        clean: dict[str, dict] = {}
        for light, setting in lights.items():
            if not isinstance(light, str) or not isinstance(setting, dict):
                raise LightsError(f"{name}: invalid light setting")
            if setting.get("power") == "off" and len(setting) == 1:
                clean[light] = {"power": "off"}
            elif "mode" in setting:
                if setting["mode"] not in protocol.MODE_VALUES or len(setting) != 1:
                    raise LightsError(f"{name}: invalid mode for {light}")
                clean[light] = {"mode": setting["mode"]}
            elif "color" in setting:
                color = setting["color"]
                brightness = setting.get("brightness", 100)
                if not isinstance(color, str) or not COLOR.fullmatch(color):
                    raise LightsError(f"{name}: invalid colour for {light}")
                if not isinstance(brightness, int) or isinstance(brightness, bool) or not 0 <= brightness <= 100:
                    raise LightsError(f"{name}: invalid brightness for {light}")
                if set(setting) - {"color", "brightness"}:
                    raise LightsError(f"{name}: invalid light setting")
                clean[light] = {"color": color.lower(), "brightness": brightness}
            else:
                raise LightsError(f"{name}: invalid light setting")
        out.append({"name": name, "lights": clean})
    return out


class PresetStore:
    def __init__(self, path: Optional[Path]) -> None:
        self.path = path

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def load(self) -> list[dict]:
        if self.path is None or not self.path.exists():
            return []
        try:
            return validate(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError, LightsError):
            return []

    def save(self, raw: object) -> list[dict]:
        if self.path is None:
            raise LightsError("presets need LIGHTS_STATE_DIR")
        presets = validate(raw)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(presets, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)
        return presets


def steps(setting: dict) -> list[tuple[str, str]]:
    if setting.get("power") == "off":
        return [("power", "off")]
    # The service switches a light on before a mode or colour.
    if "mode" in setting:
        return [("mode", setting["mode"])]
    # Colour before brightness: HappyLighting brightness scales the last colour.
    return [("color", setting["color"]), ("brightness", str(setting["brightness"]))]


async def apply(
    service: LightService,
    preset: dict,
    *,
    user: bool = True,
    queue: bool = True,
    on_success=None,
    check=None,
) -> tuple[bool, str]:
    async def one(light: str, setting: dict) -> Optional[tuple[str, str]]:
        try:
            chosen = select(light, service.devices)
            for operation, value in steps(setting):
                if check is not None and not check():
                    return None
                await service.apply_to(
                    chosen,
                    operation,
                    value,
                    user=user,
                    queue=queue,
                    on_success=on_success,
                )
                if check is not None and not check():
                    return None
        except LightsError as exc:
            return light, str(exc)
        return None

    items = list(preset["lights"].items())
    failures = [f for f in await asyncio.gather(*(one(n, s) for n, s in items)) if f]
    if not failures:
        return True, f"Preset {preset['name']} sent."
    done = len(items) - len(failures)
    queued = set(service.pending_names())
    retrying = [light for light, _ in failures if light in queued]
    failed = [f"{light}: {why}" for light, why in failures if light not in queued]
    parts = [f"Preset {preset['name']}: {done} of {len(items)} lights."]
    if retrying:
        parts.append(f"Retrying {', '.join(retrying)}.")
    if failed:
        parts.append("; ".join(failed) + ".")
    return False, " ".join(parts)
