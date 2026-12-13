"""OpenRGB SDK and service integration tests.

The fake TCP server implements just enough of the v3 protocol to pin the
handshake, controller parser, color packet and ACK handling. No desktop, RGB
hardware or OpenRGB installation is touched.
"""

from __future__ import annotations

import asyncio
import json
import struct
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lights import openrgb  # noqa: E402
from lights.service import Device, LightService, LightsError, parse_openrgb  # noqa: E402


def string(value: str) -> bytes:
    raw = value.encode() + b"\0"
    return struct.pack("<H", len(raw)) + raw


def controller_data(name: str = "Fake Controller", zones: tuple[int, ...] = (3,)) -> bytes:
    body = struct.pack("<i", 0)
    body += string(name)
    body += string("Test")
    body += string("Fake")
    body += string("1")
    body += string("")
    body += string("")
    body += struct.pack("<H", 0)  # modes
    body += struct.pack("<i", 0)  # active mode
    body += struct.pack("<H", len(zones))
    for count in zones:
        body += string("Zone")
        body += struct.pack("<I", 0)
        body += struct.pack("<III", 1, max(1, count), count)
        body += struct.pack("<H", 0)  # matrix map
    total = sum(zones)
    body += struct.pack("<H", total)
    for _ in range(total):
        body += string("LED")
        body += struct.pack("<I", 0)
    body += struct.pack("<H", total)
    body += b"\0" * (4 * total)
    return struct.pack("<I", len(body) + 4) + body


class FakeServer:
    def __init__(self) -> None:
        self.updates: list[bytes] = []
        self.updated = asyncio.Event()
        self.port = 0
        self.server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                header = await reader.readexactly(openrgb.HEADER.size)
                magic, device, packet, size = openrgb.HEADER.unpack(header)
                assert magic == openrgb.MAGIC
                data = await reader.readexactly(size) if size else b""
                if packet == openrgb.REQUEST_PROTOCOL_VERSION:
                    self.send(writer, 0, packet, struct.pack("<I", 6))
                    self.send(writer, 0, openrgb.SET_SERVER_NAME, b"Fake\0")
                elif packet == openrgb.REQUEST_CONTROLLER_COUNT:
                    self.send(writer, 0, packet, struct.pack("<I", 1))
                elif packet == openrgb.REQUEST_CONTROLLER_DATA:
                    self.send(writer, device, packet, controller_data())
                elif packet == 1100:
                    self.send(writer, device, openrgb.ACK, struct.pack("<II", 1100, 0))
                elif packet == openrgb.UPDATELEDS:
                    self.updates.append(data)
                    self.updated.set()
                    self.send(writer, device, openrgb.ACK, struct.pack("<II", 1050, 0))
                else:
                    self.send(writer, device, openrgb.ACK, struct.pack("<II", packet, 0))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    @staticmethod
    def send(writer: asyncio.StreamWriter, device: int, packet: int, data: bytes) -> None:
        writer.write(openrgb.HEADER.pack(openrgb.MAGIC, device, packet, len(data)) + data)


class ParserTests(unittest.TestCase):
    def test_parse_controller(self):
        controller = openrgb.parse_controller(0, controller_data(zones=(1, 4)))
        self.assertEqual(controller.name, "Fake Controller")
        self.assertEqual(controller.zone_leds, (1, 4))
        self.assertEqual(controller.led_count, 5)

    def test_parse_openrgb_entry(self):
        devices = parse_openrgb(
            json.dumps(
                [
                    {
                        "host": "100.64.0.2",
                        "port": 6742,
                        "name": "PC case",
                        "controller": "ASRock B360M IB-R1",
                    }
                ]
            )
        )
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].protocol, "openrgb")
        self.assertEqual(devices[0].host, "100.64.0.2")
        self.assertEqual(devices[0].port, 6742)
        self.assertEqual(devices[0].controller, "ASRock B360M IB-R1")

    def test_parse_openrgb_rejects_bad_host_and_duplicate(self):
        with self.assertRaises(LightsError):
            parse_openrgb(json.dumps([{"host": "http://bad", "name": "PC"}]))
        with self.assertRaises(LightsError):
            parse_openrgb(
                json.dumps(
                    [
                        {"host": "100.64.0.2", "name": "PC"},
                        {"host": "100.64.0.2", "port": 6742, "name": "PC 2"},
                    ]
                )
            )


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = FakeServer()
        await self.server.start()

    async def asyncTearDown(self):
        await self.server.stop()

    async def test_handshake_and_color_packet(self):
        async with openrgb.Client("127.0.0.1", self.server.port, "Fake") as client:
            self.assertEqual(client.controller.zone_leds, (3,))
            await client.set_color((255, 0, 0))
        await asyncio.wait_for(self.server.updated.wait(), 1)
        self.assertEqual(len(self.server.updates), 1)
        payload = self.server.updates[0]
        total, count = struct.unpack_from("<IH", payload, 0)
        self.assertEqual(total, len(payload))
        self.assertEqual(count, 3)
        colors = [struct.unpack_from("<I", payload, 6 + index * 4)[0] for index in range(3)]
        self.assertEqual(colors, [0x000000FF] * 3)

    async def test_timeout_is_user_facing(self):
        async def silent(reader, writer):
            try:
                await asyncio.sleep(1)
            finally:
                writer.close()

        server = await asyncio.start_server(silent, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            with self.assertRaises(openrgb.OpenRgbError):
                async with openrgb.Client("127.0.0.1", port, timeout=0.1):
                    pass
        finally:
            server.close()
            await server.wait_closed()


class FakeOpenRgbClient:
    calls: list[tuple[str, int, str, tuple[int, int, int]]] = []

    def __init__(self, host, port=6742, controller="", timeout=2.5):
        self.host = host
        self.port = port
        self.controller = controller

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def set_color(self, rgb):
        FakeOpenRgbClient.calls.append((self.host, self.port, self.controller, rgb))


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeOpenRgbClient.calls = []
        self.patch = unittest.mock.patch("lights.service.openrgb.Client", FakeOpenRgbClient)
        self.patch.start()
        self.service = LightService.from_env(
            "",
            json.dumps(
                [
                    {
                        "host": "100.64.0.2",
                        "port": 6742,
                        "name": "PC case",
                        "controller": "ASRock",
                    }
                ]
            ),
        )

    def tearDown(self):
        self.patch.stop()

    async def test_color_and_cached_brightness(self):
        await self.service.apply("PC case", "color", "#00ff00")
        await self.service.apply("PC case", "brightness", "50")
        self.assertEqual(
            FakeOpenRgbClient.calls,
            [
                ("100.64.0.2", 6742, "ASRock", (0, 255, 0)),
                ("100.64.0.2", 6742, "ASRock", (0, 128, 0)),
            ],
        )

    async def test_power_off_is_black(self):
        await self.service.apply("PC case", "power", "off")
        self.assertEqual(FakeOpenRgbClient.calls[-1][3], (0, 0, 0))

    async def test_mode_is_rejected(self):
        with self.assertRaisesRegex(LightsError, "mode is not supported"):
            await self.service.apply("PC case", "mode", "rainbow")


if __name__ == "__main__":
    unittest.main()
