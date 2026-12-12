"""Monster light behaviour: device cache, state mapping and datapoint writes.

The transport lives in ``monster_client``; this layer validates user values,
resolves spoken device and scene names against the account, and keeps the
same short-lived device-list cache the old assistant used so one voice command
does not pay for the same lookup twice.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .monster_client import (
    Device,
    MonsterClient,
    MonsterCredentialsError,
    MonsterError,
    MonsterNotConfigured,
    MonsterNotFound,
    MonsterUpstreamError,
    MonsterValidationError,
    credential_key,
)

DEVICES_TTL = 60.0

# The mode value the firmware accepts for each scene bank, the property that
# holds the slot indices, and the label shown in the Monster app.
EFFECT_FAMILIES = (
    ("static", "st", "st_pat", "Static"),
    ("dynamic", "dyn", "dyn_pat", "Dynamic"),
    ("music", "mus", "mus_pat", "Music"),
    ("DIY", "diy", "diy_pat", "DIY"),
    ("per_ic", "pic", "per_ic_pat", "Per-IC"),
)

COLOR_NAMES = {
    "red": "#ff0000",
    "green": "#00ff00",
    "blue": "#0000ff",
    "white": "#ffffff",
    "yellow": "#ffff00",
    "cyan": "#00ffff",
    "magenta": "#ff00ff",
    "orange": "#ff8000",
    "purple": "#800080",
    "pink": "#ffc0cb",
}

# "pc light", "monitor light", "light bar" and "duo" name the bar, not the
# first device the account happens to list.
PC_TARGET_RE = re.compile(
    r"(?i)(?:\b(?:monitor lights?|light bars?|duo plus|duo|pc lights?)\b|duo\+)"
)
BAR_RE = re.compile(r"(?i)\b(?:duo|light\s*bar|monitor|mnw7-2027-icw|mlb7-2027-ww)\b")

CredentialSource = Callable[[], tuple[str, str] | None]


@dataclass(frozen=True)
class Effect:
    id: str
    name: str


def profile_credentials() -> tuple[str, str] | None:
    """The account from the profile environment, or None when either is absent.

    Only the email is trimmed. ``MONSTER_PASSWORD`` is used verbatim so a
    password that starts or ends with a space still signs in.
    """
    import os

    email = os.environ.get("MONSTER_EMAIL", "").strip()
    password = os.environ.get("MONSTER_PASSWORD", "")
    if not email or not password:
        return None
    return email, password


class MonsterService:
    def __init__(
        self,
        client: MonsterClient,
        credentials: CredentialSource | None = None,
        *,
        now: Callable[[], float] | None = None,
        devices_ttl: float = DEVICES_TTL,
    ) -> None:
        self._client = client
        self._credentials = credentials or profile_credentials
        self._now = now or client._now
        self.devices_ttl = devices_ttl
        self._lock = threading.Lock()
        self._devices: list[Device] | None = None
        self._devices_at = 0.0
        self._devices_key = ""

    # -- account -----------------------------------------------------------

    def configured(self) -> bool:
        return self._credentials() is not None

    def _account(self) -> tuple[str, str]:
        credentials = self._credentials()
        if credentials is None:
            raise MonsterNotConfigured(
                "Add MONSTER_EMAIL and MONSTER_PASSWORD to the profile environment."
            )
        return credentials

    def devices(self) -> list[Device]:
        email, password = self._account()
        key = credential_key(email, password)
        with self._lock:
            if (
                self._devices is not None
                and self._devices_key == key
                and self._now() - self._devices_at < self.devices_ttl
            ):
                return list(self._devices)
        devices = self._client.devices(email, password)
        with self._lock:
            self._devices = list(devices)
            self._devices_at = self._now()
            self._devices_key = key
        return list(devices)

    def effects(self, dsn: str) -> list[Effect]:
        email, password = self._account()
        return effects(self._client.properties(email, password, dsn))

    def resolve_device(self, spoken: str = "") -> Device:
        devices = self.devices()
        if not devices:
            raise MonsterValidationError("The Monster account has no lights.")
        spoken = (spoken or "").strip()
        if not spoken:
            if len(devices) == 1:
                return devices[0]
            bar = _pc_bar(devices)
            if bar is not None:
                return bar
            raise MonsterValidationError("Specify which Monster light to control.")
        exact = [d for d in devices if spoken.casefold() in (d.name.casefold(), d.dsn.casefold())]
        if len(exact) == 1:
            return exact[0]
        if exact:
            raise MonsterValidationError("Specify a unique Monster light.")
        if PC_TARGET_RE.fullmatch(spoken):
            bar = devices[0] if len(devices) == 1 else _pc_bar(devices)
            if bar is None:
                raise MonsterValidationError("Specify which Monster light to control.")
            return bar
        # Only a unique fragment of a name can select a device.
        matches = [
            device
            for device in devices
            if spoken.casefold() in device.name.casefold()
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise MonsterValidationError(
                f"Which Monster light do you mean by {spoken}?"
            )
        raise MonsterValidationError(f"I couldn't find a Monster light called {spoken}.")

    def resolve_scene(self, dsn: str, spoken: str = "") -> Effect:
        effects_here = self.effects(dsn)
        if not effects_here:
            raise MonsterValidationError("That light has no saved scenes.")
        spoken = (spoken or "").strip()
        if not spoken:
            raise MonsterValidationError("Which scene should I set?")
        for effect in effects_here:
            if effect.id == spoken:
                return effect
        folded = spoken.casefold()
        exact = [effect for effect in effects_here if effect.name.casefold() == folded]
        if len(exact) == 1:
            return exact[0]
        short = [
            effect
            for effect in effects_here
            if effect.name.split(": ", 1)[-1].casefold() == folded
        ]
        if len(short) == 1:
            return short[0]
        fragments = [effect for effect in effects_here if folded in effect.name.casefold()]
        if len(fragments) == 1:
            return fragments[0]
        if len(fragments) > 1:
            raise MonsterValidationError(f"Which scene do you mean by {spoken}?")
        raise MonsterValidationError(
            f"I couldn't find a scene called {spoken} on that light."
        )

    # -- writes ------------------------------------------------------------

    def apply(self, dsn: str, action: str, value: Any) -> None:
        """Write one property group. Mode-changing writes send mode first."""
        email, password = self._account()
        if not any(device.dsn == dsn for device in self.devices()):
            raise MonsterValidationError("Choose a Monster light on the account.")

        if action == "power":
            state = str(value).strip().lower()
            if state not in {"on", "off"}:
                raise MonsterValidationError("Power takes on or off.")
            self._client.set_property(
                email, password, dsn, "power", 1 if state == "on" else 0
            )
            return
        if action == "brightness":
            try:
                level = int(
                    str(value).strip().lower().rstrip("%").removesuffix("percent").strip()
                )
            except (TypeError, ValueError) as exc:
                raise MonsterValidationError("Brightness takes 0 to 100.") from exc
            if level < 0 or level > 100:
                raise MonsterValidationError("Brightness takes 0 to 100.")
            props = self._client.properties(email, password, dsn)
            name = "brightness" if _string_prop(props, "mode") == "white" else "color_bright"
            if name not in props:
                name = "color_bright"
            self._client.set_property(email, password, dsn, name, level)
            return
        if action == "color":
            packed = parse_hex_color(str(value))
            self._client.set_property(email, password, dsn, "mode", "color")
            self._client.set_property(email, password, dsn, "color_select", packed)
            return
        if action == "white":
            kelvin = parse_kelvin(str(value))
            self._client.set_property(email, password, dsn, "mode", "white")
            self._client.set_property(
                email, password, dsn, "color_temp", kelvin_to_ct(kelvin)
            )
            return
        if action == "effect":
            mode, prop, index = parse_effect_id(str(value))
            self._client.set_property(email, password, dsn, "mode", mode)
            self._client.set_property(email, password, dsn, prop, index)
            return
        raise MonsterValidationError(f"Unknown Monster action {action}.")

    # -- reads -------------------------------------------------------------

    def view(self) -> dict[str, Any]:
        if not self.configured():
            return {
                "configured": False,
                "status": "Add MONSTER_EMAIL and MONSTER_PASSWORD to the profile environment.",
                "error": "",
                "devices": [],
            }
        try:
            devices = self.devices()
        except MonsterError as exc:
            return {
                "configured": True,
                "status": "",
                "error": friendly(exc),
                "devices": [],
            }
        view: dict[str, Any] = {
            "configured": True,
            "status": f"{len(devices)} light{'s' if len(devices) != 1 else ''}"
            if devices
            else "The Monster account has no lights.",
            "error": "",
            "devices": [],
        }
        email, password = self._account()
        for device in devices:
            device_view: dict[str, Any] = {
                "dsn": device.dsn,
                "name": device.name,
                "model": device.model,
                "error": "",
            }
            try:
                props = self._client.properties(email, password, device.dsn)
            except MonsterError as exc:
                device_view["error"] = friendly(exc)
                view["devices"].append(device_view)
                continue
            device_view.update(device_state(props))
            view["devices"].append(device_view)
        return view


def device_state(props: dict[str, Any]) -> dict[str, Any]:
    mode = _string_prop(props, "mode")
    dimmers = ("brightness", "color_bright") if mode == "white" else ("color_bright", "brightness")
    state = {
        "mode": mode,
        "scenes": [{"id": effect.id, "name": effect.name} for effect in effects(props)],
    }
    # A missing reading is different from a valid zero.
    power = _int_prop(props, "power")
    if power is not None:
        state["on"] = bool(power)
    for name in dimmers:
        value = _int_prop(props, name)
        if value is not None:
            state["brightness"] = _clamp(value, 0, 100)
            break
    packed = _int_prop(props, "color_select")
    if packed is not None:
        state["color"] = f"#{packed & 0xffffff:06x}"
    temperature = _int_prop(props, "color_temp")
    if temperature is not None:
        state["kelvin"] = ct_to_kelvin(temperature)
    return state


def effects(props: dict[str, Any]) -> list[Effect]:
    out: list[Effect] = []
    for mode, slot, pattern, label in EFFECT_FAMILIES:
        for index in range(16):
            raw = _string_prop(props, f"{slot}{index:02d}")
            if not raw:
                continue
            try:
                slot_name = json.loads(raw).get("n")
            except (ValueError, AttributeError):
                continue
            if not isinstance(slot_name, str) or not slot_name:
                continue
            out.append(
                Effect(
                    id=f"{mode}:{pattern}:{index}",
                    name=f"{label}: {slot_name}",
                )
            )
    return sorted(out, key=lambda effect: effect.name)


def parse_effect_id(value: str) -> tuple[str, str, int]:
    parts = value.split(":")
    if len(parts) != 3:
        raise MonsterValidationError("Choose a scene.")
    for mode, _slot, pattern, _label in EFFECT_FAMILIES:
        if mode == parts[0] and pattern == parts[1]:
            try:
                index = int(parts[2])
            except ValueError as exc:
                raise MonsterValidationError("Choose a scene.") from exc
            if 0 <= index <= 15:
                return mode, pattern, index
    raise MonsterValidationError("Choose a scene.")


def parse_hex_color(value: str) -> int:
    raw = value.strip()
    if raw.lower() in COLOR_NAMES:
        raw = COLOR_NAMES[raw.lower()]
    if not re.fullmatch(r"#?[0-9a-fA-F]{6}", raw):
        raise MonsterValidationError("Colour takes #rrggbb or a colour name.")
    return int(raw.removeprefix("#"), 16)


def parse_kelvin(value: str) -> int:
    cleaned = value.strip().lower()
    words = {"warm": 2700, "warm white": 2700, "warm_white": 2700,
             "cool": 4000, "cool white": 4000, "cool_white": 4000,
             "daylight": 6500}
    if cleaned in words:
        return words[cleaned]
    number = cleaned.removesuffix("kelvin").removesuffix("k").strip()
    try:
        kelvin = int(number)
    except ValueError as exc:
        raise MonsterValidationError(
            "White takes 2000 to 7000 kelvin, or warm, cool, daylight."
        ) from exc
    if kelvin < 2000 or kelvin > 7000:
        raise MonsterValidationError(
            "White takes 2000 to 7000 kelvin, or warm, cool, daylight."
        )
    return kelvin


def kelvin_to_ct(kelvin: int) -> int:
    kelvin = _clamp(kelvin, 2700, 6500)
    return (kelvin - 2700) * 100 // (6500 - 2700)


def ct_to_kelvin(ct: int) -> int:
    ct = _clamp(ct, 0, 100)
    return 2700 + ct * (6500 - 2700) // 100


def _pc_bar(devices: list[Device]) -> Device | None:
    matches = [
        device
        for device in devices
        if BAR_RE.search(device.name) or BAR_RE.search(device.model)
    ]
    return matches[0] if len(matches) == 1 else None


def _string_prop(props: dict[str, Any], name: str) -> str:
    raw = props.get(name)
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, bool):
        return "true" if raw else "false"
    if isinstance(raw, (int, float)):
        return str(int(raw))
    return ""


def _int_prop(props: dict[str, Any], name: str) -> int | None:
    raw = props.get(name)
    if isinstance(raw, bool):
        return 1 if raw else 0
    if isinstance(raw, (int, float)):
        return int(raw)
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value == "true":
            return 1
        if value == "false":
            return 0
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _clamp(number: int, low: int, high: int) -> int:
    return max(low, min(high, number))


def friendly(exc: MonsterError) -> str:
    """One page-sized sentence; never an upstream body or credential."""
    if isinstance(exc, MonsterNotConfigured):
        return (
            "Monster lights need MONSTER_EMAIL and MONSTER_PASSWORD in the profile "
            "environment."
        )
    if isinstance(exc, MonsterCredentialsError):
        return "Monster rejected the email or password."
    if isinstance(exc, MonsterNotFound):
        return "The Monster cloud does not know that light any more."
    if isinstance(exc, MonsterUpstreamError):
        status = getattr(exc, "status", None)
        if isinstance(status, int):
            return f"Monster answered HTTP {status}."
        return "Monster did not answer."
    if isinstance(exc, MonsterValidationError):
        return str(exc)
    return "Monster request failed."
