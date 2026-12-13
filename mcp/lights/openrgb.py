"""Minimal OpenRGB SDK client for the saved OpenRGB controllers.

The OpenRGB SDK is a small binary TCP protocol. This module implements only the
handshake, controller discovery, and the color update packet needed by the
lights service. It deliberately does not depend on ``openrgb-python`` (which is
GPL-3.0) and never shells out to the desktop.

The SDK has no authentication. Reachability and trust come from the tailnet and
the Compose network boundary; keep ``/healthz`` local so a sleeping desktop
cannot flap the lights service.
"""

from __future__ import annotations

import asyncio
import struct
from dataclasses import dataclass

PROTOCOL_NAME = "openrgb"
MAGIC = b"ORGB"
HEADER = struct.Struct("<4sIII")
MAX_PACKET = 8 * 1024 * 1024
PROTOCOL = 3
DEFAULT_PORT = 6742
DEFAULT_TIMEOUT = 2.5

REQUEST_CONTROLLER_COUNT = 0
REQUEST_CONTROLLER_DATA = 1
ACK = 10
REQUEST_PROTOCOL_VERSION = 40
SET_CLIENT_NAME = 50
SET_SERVER_NAME = 51
SET_SERVER_FLAGS = 53
SET_SERVER_HOSTNAME = 55
UPDATELEDS = 1050
SETCUSTOMMODE = 1100


class OpenRgbError(Exception):
    """A user-facing OpenRGB failure; safe to return in a tool result."""


@dataclass(frozen=True)
class Controller:
    index: int
    name: str
    zone_leds: tuple[int, ...]

    @property
    def led_count(self) -> int:
        return sum(self.zone_leds)


def canonical_color(value: str) -> tuple[int, int, int]:
    raw = value.strip().lstrip("#")
    if len(raw) != 6:
        raise OpenRgbError("invalid color value")
    try:
        return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)
    except ValueError as exc:
        raise OpenRgbError("invalid color value") from exc


def scale_color(color: tuple[int, int, int], percent: int) -> tuple[int, int, int]:
    if percent < 0 or percent > 100:
        raise OpenRgbError("invalid brightness value")

    def channel(value: int) -> int:
        if percent == 0 or value == 0:
            return 0
        return min(255, max(1, (value * percent + 50) // 100))

    return channel(color[0]), channel(color[1]), channel(color[2])


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0
        # The server prefixes controller data with its total byte size.
        if len(data) < 4:
            raise OpenRgbError("short OpenRGB controller data")
        size = struct.unpack_from("<I", data, 0)[0]
        if size != len(data):
            raise OpenRgbError("invalid OpenRGB controller data size")
        self.pos = 4

    def take(self, size: int) -> bytes:
        end = self.pos + size
        if end > len(self.data):
            raise OpenRgbError("short OpenRGB controller data")
        chunk = self.data[self.pos : end]
        self.pos = end
        return chunk

    def u16(self) -> int:
        return struct.unpack("<H", self.take(2))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def i32(self) -> int:
        return struct.unpack("<i", self.take(4))[0]

    def string(self) -> str:
        raw = self.take(self.u16())
        return raw.split(b"\0", 1)[0].decode("utf-8", "replace")

    def skip(self, size: int) -> None:
        self.take(size)


def _skip_mode(reader: _Reader) -> None:
    reader.string()
    reader.i32()  # value
    reader.u32()  # flags
    reader.skip(8)  # speed_min, speed_max
    reader.skip(8)  # brightness_min, brightness_max (v3+)
    reader.skip(8)  # colors_min, colors_max
    reader.skip(4)  # speed
    reader.skip(4)  # brightness (v3+)
    reader.skip(4)  # direction
    reader.skip(4)  # color_mode
    reader.skip(reader.u16() * 4)  # mode colors


def _skip_zone(reader: _Reader) -> int:
    reader.string()
    reader.u32()  # type
    reader.skip(4)  # leds_min
    reader.skip(4)  # leds_max
    count = reader.u32()
    reader.skip(reader.u16())  # matrix map
    return count


def parse_controller(index: int, data: bytes) -> Controller:
    reader = _Reader(data)
    reader.i32()  # device type
    name = reader.string()
    reader.string()  # vendor (protocol 1+)
    reader.string()  # description
    reader.string()  # version
    reader.string()  # serial
    reader.string()  # location
    modes = reader.u16()
    reader.i32()  # active mode
    for _ in range(modes):
        _skip_mode(reader)
    zones = reader.u16()
    zone_leds = tuple(_skip_zone(reader) for _ in range(zones))
    leds = reader.u16()
    for _ in range(leds):
        reader.string()
        reader.skip(4)  # LED value (protocol < 6)
    colors = reader.u16()
    reader.skip(colors * 4)
    return Controller(index=index, name=name, zone_leds=zone_leds)


def _color_int(rgb: tuple[int, int, int]) -> int:
    # OpenRGB's RGBColor is 0x00BBGGRR, little-endian on the wire.
    return (rgb[2] << 16) | (rgb[1] << 8) | rgb[0]


class Client:
    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        controller: str = "",
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.host = host
        self.port = port
        self.wanted = controller.strip()
        self.timeout = timeout
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.controller: Controller | None = None

    async def __aenter__(self) -> "Client":
        try:
            self.reader, self.writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), timeout=self.timeout
            )
            await self._send(0, SET_CLIENT_NAME, b"clanka\0")
            await self._send(0, REQUEST_PROTOCOL_VERSION, struct.pack("<I", PROTOCOL))
            await self._send(0, REQUEST_CONTROLLER_COUNT)
            _, count_data = await self._reply(REQUEST_CONTROLLER_COUNT)
            count = struct.unpack("<I", count_data)[0]
            if count < 1:
                raise OpenRgbError("OpenRGB server has no controllers")
            chosen = await self._choose(count)
            await self._send(chosen, REQUEST_CONTROLLER_DATA, struct.pack("<I", PROTOCOL))
            _, data = await self._reply(REQUEST_CONTROLLER_DATA, chosen)
            self.controller = parse_controller(chosen, data)
            return self
        except asyncio.TimeoutError as exc:
            await self.close()
            raise OpenRgbError(f"OpenRGB did not answer within {self.timeout:g}s") from exc
        except (OSError, asyncio.IncompleteReadError, struct.error) as exc:
            await self.close()
            raise OpenRgbError(f"OpenRGB connection failed: {type(exc).__name__}") from exc
        except Exception:
            await self.close()
            raise

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self.writer is not None:
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except Exception:  # noqa: BLE001 - already gone
                pass
            self.writer = None
            self.reader = None

    async def _send(self, device: int, packet: int, data: bytes = b"") -> None:
        if self.writer is None:
            raise OpenRgbError("OpenRGB is not connected")
        self.writer.write(HEADER.pack(MAGIC, device, packet, len(data)) + data)
        await self.writer.drain()

    async def _recv(self) -> tuple[int, int, bytes]:
        if self.reader is None:
            raise OpenRgbError("OpenRGB is not connected")
        header = await asyncio.wait_for(self.reader.readexactly(HEADER.size), timeout=self.timeout)
        magic, device, packet, size = HEADER.unpack(header)
        if magic != MAGIC:
            raise OpenRgbError("OpenRGB sent an invalid packet")
        if size > MAX_PACKET:
            raise OpenRgbError("OpenRGB packet is too large")
        data = await asyncio.wait_for(self.reader.readexactly(size), timeout=self.timeout) if size else b""
        return device, packet, data

    async def _reply(self, packet: int, device: int | None = None) -> tuple[int, bytes]:
        while True:
            got_device, got_packet, data = await self._recv()
            if got_packet == packet and (device is None or got_device == device):
                return got_device, data

    async def _ack(self, packet: int) -> None:
        while True:
            _, got_packet, data = await self._recv()
            if got_packet != ACK:
                continue
            if len(data) < 8:
                raise OpenRgbError("invalid OpenRGB acknowledgement")
            acked, status = struct.unpack_from("<II", data, 0)
            if acked != packet:
                continue
            if status != 0:
                raise OpenRgbError(f"OpenRGB rejected the command (status {status})")
            return

    async def _choose(self, count: int) -> int:
        if not self.wanted:
            return 0
        matches: list[tuple[int, str]] = []
        for index in range(count):
            # The server only sends full controller data, so request each name
            # once and reuse the response in __aenter__ would cost an extra
            # round trip. Match after parsing instead: request the wanted one
            # only when there is one controller, otherwise compare all names.
            await self._send(index, REQUEST_CONTROLLER_DATA, struct.pack("<I", PROTOCOL))
            _, data = await self._reply(REQUEST_CONTROLLER_DATA, index)
            controller = parse_controller(index, data)
            if self.wanted.casefold() == controller.name.casefold():
                return index
            if self.wanted.casefold() in controller.name.casefold():
                matches.append((index, controller.name))
        if len(matches) == 1:
            return matches[0][0]
        if matches:
            raise OpenRgbError("OpenRGB controller name is ambiguous")
        raise OpenRgbError(f"OpenRGB controller {self.wanted!r} was not found")

    async def set_color(self, rgb: tuple[int, int, int], led_count: int | None = None) -> None:
        if self.controller is None:
            raise OpenRgbError("OpenRGB controller is not loaded")
        count = led_count or self.controller.led_count
        if count < 1:
            raise OpenRgbError("OpenRGB controller has no LEDs")
        await self._send(self.controller.index, SETCUSTOMMODE)
        payload = struct.pack("<IH", 4 + 2 + count * 4, count)
        payload += b"".join(struct.pack("<I", _color_int(rgb)) for _ in range(count))
        await self._send(self.controller.index, UPDATELEDS, payload)
        await self._ack(UPDATELEDS)
