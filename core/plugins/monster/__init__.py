"""hermes-monster — Monster Smart Lighting tools for Hermes Agent.

Registers six tools over the Ayla cloud the Monster Smart Lighting app uses:
one read (``monster_list``) and five writes (``monster_power``,
``monster_brightness``, ``monster_color``, ``monster_white``,
``monster_scene``). The account comes only from the profile environment
(``MONSTER_EMAIL`` / ``MONSTER_PASSWORD``); without both values the tools
register but stay unavailable, so a missing secret never becomes a runtime
error.

Wiring goes only through the public plugin API (``ctx.register_tool``).
"""

from __future__ import annotations

from . import monster_tools as _t

TOOLSET = _t.TOOLSET

_TOOLS = (
    ("monster_list", _t.MONSTER_LIST_SCHEMA, _t.handle_monster_list, "💡"),
    ("monster_power", _t.MONSTER_POWER_SCHEMA, _t.handle_monster_power, "💡"),
    ("monster_brightness", _t.MONSTER_BRIGHTNESS_SCHEMA, _t.handle_monster_brightness, "🔆"),
    ("monster_color", _t.MONSTER_COLOR_SCHEMA, _t.handle_monster_color, "🎨"),
    ("monster_white", _t.MONSTER_WHITE_SCHEMA, _t.handle_monster_white, "🌡️"),
    ("monster_scene", _t.MONSTER_SCENE_SCHEMA, _t.handle_monster_scene, "🎬"),
)


def register(ctx) -> None:
    """Plugin entry point — called by the Hermes plugin loader."""
    for name, schema, handler, emoji in _TOOLS:
        ctx.register_tool(
            name=name,
            toolset=TOOLSET,
            schema=schema,
            handler=handler,
            check_fn=_t.check_available,
            emoji=emoji,
        )


__all__ = ["register"]
