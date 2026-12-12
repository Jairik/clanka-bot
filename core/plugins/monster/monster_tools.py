"""The six Monster tool handlers and their schemas.

Handlers return the JSON string shape Hermes tools use. Credentials are read
only from the profile environment (``MONSTER_EMAIL`` / ``MONSTER_PASSWORD``);
when either is absent the tools register but stay unavailable through
``check_available``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from .monster_client import MonsterClient, MonsterError, MonsterValidationError
from .monster_service import (
    MonsterService,
    friendly,
    profile_credentials,
)

logger = logging.getLogger(__name__)

try:  # Hermes supplies these inside the runtime; tests run without it.
    from tools.registry import tool_error as _hermes_tool_error
    from tools.registry import tool_result as _hermes_tool_result
except ImportError:  # pragma: no cover - exercised only inside Hermes
    _hermes_tool_error = None
    _hermes_tool_result = None

TOOLSET = "monster"

_SERVICE: MonsterService | None = None


def check_available() -> bool:
    """Tools are available only when the profile holds both account values."""
    return profile_credentials() is not None


def _service() -> MonsterService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = MonsterService(MonsterClient())
    return _SERVICE


def _tool_result(payload: dict[str, Any]) -> str:
    if _hermes_tool_result is not None:
        return _hermes_tool_result(payload)
    return json.dumps(payload, ensure_ascii=False)


def _tool_error(message: str) -> str:
    if _hermes_tool_error is not None:
        return _hermes_tool_error(message)
    return json.dumps({"error": message}, ensure_ascii=False)


def _handle(run: Callable[[dict[str, Any]], dict[str, Any]]) -> Callable[..., str]:
    def handle(args: dict[str, Any] | None = None, **_kwargs: Any) -> str:
        try:
            return _tool_result(run(args or {}))
        except MonsterError as exc:
            return _tool_error(friendly(exc))
        except Exception:  # noqa: BLE001 - never expose upstream data to Hermes
            logger.error("Monster tool failed")
            return _tool_error("Monster request failed.")

    return handle


def _text_arg(args: dict[str, Any], *names: str) -> str:
    for name in names:
        value = args.get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _require(value: str, message: str) -> str:
    if not value:
        raise MonsterValidationError(message)
    return value


def _act(action: str, args: dict[str, Any], value: str) -> dict[str, Any]:
    service = _service()
    device = service.resolve_device(_text_arg(args, "device"))
    service.apply(device.dsn, action, value)
    return {
        "success": True,
        "action": action,
        "device": device.name,
        "dsn": device.dsn,
        "reply": "Done.",
    }


def _list(args: dict[str, Any]) -> dict[str, Any]:
    return _service().view()


def _power(args: dict[str, Any]) -> dict[str, Any]:
    state = _require(_text_arg(args, "value"), "Power takes on or off.").lower()
    if state not in {"on", "off"}:
        raise MonsterValidationError("Power takes on or off.")
    return _act("power", args, state)


def _brightness(args: dict[str, Any]) -> dict[str, Any]:
    value = _require(
        _text_arg(args, "value"), "Brightness takes 0 to 100."
    )
    return _act("brightness", args, value)


def _color(args: dict[str, Any]) -> dict[str, Any]:
    value = _require(
        _text_arg(args, "value"),
        "Colour takes #rrggbb or a colour name.",
    )
    return _act("color", args, value)


def _white(args: dict[str, Any]) -> dict[str, Any]:
    value = _require(
        _text_arg(args, "value"),
        "White takes 2000 to 7000 kelvin, or warm, cool, daylight.",
    )
    return _act("white", args, value)


def _scene(args: dict[str, Any]) -> dict[str, Any]:
    spoken = _require(
        _text_arg(args, "value", "scene"), "Which scene should I set?"
    )
    service = _service()
    device = service.resolve_device(_text_arg(args, "device"))
    effect = service.resolve_scene(device.dsn, spoken)
    service.apply(device.dsn, "effect", effect.id)
    return {
        "success": True,
        "action": "scene",
        "device": device.name,
        "dsn": device.dsn,
        "scene": effect.name,
        "reply": "Done.",
    }


handle_monster_list = _handle(_list)
handle_monster_power = _handle(_power)
handle_monster_brightness = _handle(_brightness)
handle_monster_color = _handle(_color)
handle_monster_white = _handle(_white)
handle_monster_scene = _handle(_scene)


def _schema(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": list(required),
        },
    }


_DEVICE = {
    "type": "string",
    "description": (
        "Monster cloud device name, or a generic target such as 'pc light', "
        "'monitor light' or 'light bar'. Omit it when the account has one light."
    ),
}

MONSTER_LIST_SCHEMA = _schema(
    "monster_list",
    "List the Monster account's lights with their last cloud state, including saved scenes.",
    {},
)

MONSTER_POWER_SCHEMA = _schema(
    "monster_power",
    "Turn a Monster PC / desk light on or off.",
    {"device": _DEVICE, "value": {"type": "string", "enum": ["on", "off"]}},
    ("value",),
)

MONSTER_BRIGHTNESS_SCHEMA = _schema(
    "monster_brightness",
    (
        "Set a Monster light's brightness from 0 to 100. Drives the white "
        "dimmer in white mode and the colour dimmer otherwise."
    ),
    {
        "device": _DEVICE,
        "value": {
            "oneOf": [
                {"type": "integer", "minimum": 0, "maximum": 100},
                {"type": "string"},
            ],
            "description": "Brightness 0-100.",
        },
    },
    ("value",),
)

MONSTER_COLOR_SCHEMA = _schema(
    "monster_color",
    "Set a Monster light's colour from #RRGGBB or a colour name such as red, blue or purple.",
    {"device": _DEVICE, "value": {"type": "string"}},
    ("value",),
)

MONSTER_WHITE_SCHEMA = _schema(
    "monster_white",
    "Set a Monster light's white temperature: 2000-7000 kelvin, or warm, cool or daylight.",
    {"device": _DEVICE, "value": {"type": "string"}},
    ("value",),
)

MONSTER_SCENE_SCHEMA = _schema(
    "monster_scene",
    "Set a saved scene on a Monster light by scene name or scene id.",
    {"device": _DEVICE, "value": {"type": "string"}},
    ("value",),
)
