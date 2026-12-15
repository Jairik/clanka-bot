"""Wire encoders for the two saved BLE controller families.

This is a direct port of the legacy Go driver in
``assistant/internal/lights/protocol.go`` (itself based on the community
reverse-engineering for ELK-BLEDOM / Lotus Lantern and HappyLighting). The
byte sequences are pinned by the tests below; keep them stable so an existing
configured controller behaves exactly as it did under the Go assistant.

Only the four capabilities the old Tool had are exposed: power, color,
brightness and mode. The protocol never reads state back, so callers must
report "command sent", not a physical state change.
"""

from __future__ import annotations

LOTUS = "lotus"
# ELK-BLEDOB firmware: same FFF3 characteristic, different framing
# (https://github.com/8none1/elk-bledob#bluetooth-le-commands).
BLEDOB = "bledob"
HAPPY = "happy"
PROTOCOLS = (LOTUS, BLEDOB, HAPPY)

LOTUS_CHARACTERISTIC = "0000fff3-0000-1000-8000-00805f9b34fb"
HAPPY_CHARACTERISTIC = "0000ffd9-0000-1000-8000-00805f9b34fb"

_MODES = {
    LOTUS: {"rainbow": 0x88, "pulse": 0x8B, "strobe": 0x96},
    BLEDOB: {"rainbow": 0x88, "pulse": 0x8B, "strobe": 0x96},
    HAPPY: {"rainbow": 0x25, "pulse": 0x26, "strobe": 0x30},
}

POWER_VALUES = ("on", "off")
MODE_VALUES = tuple(_MODES[LOTUS])


def characteristic(protocol: str) -> str:
    if protocol == HAPPY:
        return HAPPY_CHARACTERISTIC
    return LOTUS_CHARACTERISTIC


def canonical_color(value: str) -> str:
    raw = value.strip().lstrip("#")
    if len(raw) != 6:
        raise ValueError("invalid color value")
    try:
        int(raw, 16)
    except ValueError as exc:
        raise ValueError("invalid color value") from exc
    return "#" + raw.lower()


def _scale(channel: int, percent: int) -> int:
    if percent == 0 or channel == 0:
        return 0
    scaled = (channel * percent + 50) // 100
    return min(255, max(1, scaled))


def _happy_brightness(percent: int, color: str) -> bytes:
    if not color:
        value = percent * 255 // 100
        return bytes((0x56, value, value, value, 0, 0xF0, 0xAA))
    rgb = bytes.fromhex(canonical_color(color)[1:])
    return bytes((0x56, _scale(rgb[0], percent), _scale(rgb[1], percent), _scale(rgb[2], percent), 0, 0xF0, 0xAA))


def encode(protocol: str, operation: str, value: str, color: str = "") -> bytes:
    """Encode one operation. Raises ValueError for an invalid protocol/value."""
    if protocol not in PROTOCOLS:
        raise ValueError("choose lotus, bledob or happy")
    happy = protocol == HAPPY
    bledob = protocol == BLEDOB

    if operation == "power":
        if value not in POWER_VALUES:
            raise ValueError("invalid power value")
        if happy:
            return bytes((0xCC, 0x23 if value == "on" else 0x24, 0x33))
        if bledob:
            return bytes((0x7E, 7, 4, 0xFF if value == "on" else 0, 0, 1 if value == "on" else 0, 2, 1, 0xEF))
        level = 0xF0 if value == "on" else 0
        return bytes((0x7E, 0, 4, level, 0, 1 if value == "on" else 0, 0xFF, 0, 0xEF))

    if operation == "color":
        rgb = bytes.fromhex(canonical_color(value)[1:])
        if happy:
            return bytes((0x56, rgb[0], rgb[1], rgb[2], 0, 0xF0, 0xAA))
        if bledob:
            return bytes((0x7E, 7, 5, 3, rgb[0], rgb[1], rgb[2], 0x10, 0xEF))
        return bytes((0x7E, 0, 5, 3, rgb[0], rgb[1], rgb[2], 0, 0xEF))

    if operation == "brightness":
        try:
            percent = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid brightness value") from exc
        if percent < 0 or percent > 100:
            raise ValueError("invalid brightness value")
        if happy:
            # This protocol's only level control is another RGB write.
            return _happy_brightness(percent, color)
        if bledob:
            return bytes((0x7E, 4, 1, percent, 1, 0xFF, 2, 1, 0xEF))
        return bytes((0x7E, 0, 1, percent, 0xFF, 0, 0xFF, 0, 0xEF))

    if operation == "mode":
        mode = _MODES[protocol].get(value)
        if mode is None:
            raise ValueError("invalid mode value")
        if happy:
            return bytes((0xBB, mode, 0x10, 0x44))
        if bledob:
            return bytes((0x7E, 7, 3, mode, 3, 0xFF, 0xFF, 0, 0xEF))
        return bytes((0x7E, 0, 3, mode, 3, 0, 0, 0, 0xEF))

    raise ValueError(f"invalid {operation} value")
