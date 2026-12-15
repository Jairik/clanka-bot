"""Effects HTTP API, sunrise ramp, baseline restore and prepare-hold tests."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from lights import mcp as mcp_module  # noqa: E402
from lights import protocol  # noqa: E402
from lights.ble import BleSessions  # noqa: E402
from lights.effects import (  # noqa: E402
    CATCH_UP_POLL_SECONDS,
    CATCH_UP_SECONDS,
    BaselineStore,
    EffectEngine,
    sunrise_color,
)
from lights.mcp import LightsMcp  # noqa: E402
from lights.presets import PresetStore  # noqa: E402
from lights.service import LightService, parse_devices, parse_openrgb  # noqa: E402
from lights.web import run_preset, set_lights  # noqa: E402
from test_lights import ClientFactory, FakeClient  # noqa: E402

DEVICES = json.dumps(
    [
        {"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "lotus"},
        {"address": "11:22:33:44:55:66", "name": "Shelf", "protocol": "happy"},
    ]
)
DESK = "AA:BB:CC:DD:EE:FF"
SHELF = "11:22:33:44:55:66"
TOKEN = "lights-fixture-token-0123456789"


class FakeSleeper:
    """A controllable sleep: every requested delay waits for the test."""

    def __init__(self) -> None:
        self.requests: asyncio.Queue = asyncio.Queue()

    async def sleep(self, delay: float) -> None:
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        await self.requests.put((delay, future))
        await future

    async def next(self, timeout: float = 1.0) -> tuple[float, asyncio.Future]:
        return await asyncio.wait_for(self.requests.get(), timeout)

    async def release(self, future: asyncio.Future, advance: float = 0.0, clock=None) -> None:
        if clock is not None and advance:
            clock[0] += advance
        if not future.done():
            future.set_result(None)
        await asyncio.sleep(0)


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


class EffectsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.factory = ClientFactory()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = [1000.0]
        self.mono = [1000.0]
        self.audio = {"playing": False}
        self.sleeper = FakeSleeper()

        async def probe():
            return self.audio["playing"]

        self.sessions = BleSessions(
            client_factory=self.factory,
            idle_s=60,
            pace=0,
            clock=lambda: self.mono[0],
            is_audio_playing=probe,
        )
        self.service = LightService(parse_devices(DEVICES), self.sessions)
        self.store = PresetStore(Path(self.tmp.name) / "presets.json")
        self.engine = EffectEngine(
            self.service,
            self.store,
            Path(self.tmp.name) / "baseline.json",
            clock=lambda: self.now[0],
            sleep=self.sleeper.sleep,
        )
        self.token = TOKEN
        self.mcp = LightsMcp(self.service, self.token)
        self.server = await asyncio.start_server(
            lambda r, w: mcp_module.handle(r, w, self.mcp, self.token), "127.0.0.1", 0
        )
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()
        await self.engine.close()
        await self.service.sessions.close_all()

    async def request(self, method, path, payload=None, token="auto"):
        if token == "auto":
            token = self.token
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        if payload is None:
            body = b""
        elif isinstance(payload, bytes):
            body = payload
        else:
            body = json.dumps(payload).encode()
        headers = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1", "Connection: close"]
        if token is not None:
            headers.append(f"Authorization: Bearer {token}")
        if body:
            headers.append("Content-Type: application/json")
            headers.append(f"Content-Length: {len(body)}")
        writer.write(("\r\n".join(headers) + "\r\n\r\n").encode() + body)
        await writer.drain()
        raw = await reader.read()
        writer.close()
        head, _, rest = raw.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        return status, rest

    async def json_request(self, method, path, payload=None, token="auto"):
        status, body = await self.request(method, path, payload, token)
        return status, json.loads(body) if body else None

    def writes_for(self, address):
        return [w for c in self.factory.clients if c.address == address for w in c.writes]

    def hexes_for(self, address):
        return [data.hex() for _, data in self.writes_for(address)]

    def total_writes(self):
        return sum(len(c.writes) for c in self.factory.clients)

    async def wait_for(self, predicate, timeout=1.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return False

    def expected(self, protocol_name, operation, value, color=""):
        return protocol.encode(protocol_name, operation, value, color).hex()

    async def connect_light(self, address):
        """Reconnect one light the way the keepalive would: no writes."""
        await self.sessions.hold([address], 30)
        self.assertTrue(await self.wait_for(lambda: self.sessions.is_connected(address)))

    async def test_palette_stops_and_interpolation(self):
        self.assertEqual(sunrise_color(0.0), "#1a0200")
        self.assertEqual(sunrise_color(0.25), "#5a0c00")
        self.assertEqual(sunrise_color(0.5), "#c83c00")
        self.assertEqual(sunrise_color(0.75), "#ff8c28")
        self.assertEqual(sunrise_color(1.0), "#ffd6a0")
        self.assertEqual(sunrise_color(-5), "#1a0200")
        self.assertEqual(sunrise_color(5), "#ffd6a0")
        self.assertEqual(sunrise_color(0.125), "#3a0700")

    async def test_effects_require_bearer(self):
        for method, path, payload in (
            ("GET", "/v1/effects", None),
            ("PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ff0000"}),
            ("DELETE", "/v1/effects/alarm", None),
            ("POST", "/v1/prepare", {"seconds": 5}),
        ):
            for token in (None, "", "wrong-token"):
                with self.subTest(method=method, path=path, token=token):
                    status, _ = await self.request(method, path, payload, token)
                    self.assertEqual(status, 401)
        self.assertEqual(self.total_writes(), 0)
        status, data = await self.json_request("GET", "/v1/effects")
        self.assertEqual(status, 200)
        self.assertEqual(data["effects"], [])

    async def test_unknown_route_and_disabled_service(self):
        status, _ = await self.request("GET", "/v1/nope")
        self.assertEqual(status, 404)
        disabled = await asyncio.start_server(
            lambda r, w: mcp_module.handle(r, w, None, TOKEN), "127.0.0.1", 0
        )
        try:
            port = disabled.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET /v1/effects HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            await writer.drain()
            raw = await reader.read()
            writer.close()
            self.assertTrue(raw.startswith(b"HTTP/1.1 503"))
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"POST /v1/prepare HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            await writer.drain()
            raw = await reader.read()
            writer.close()
            self.assertTrue(raw.startswith(b"HTTP/1.1 503"))
        finally:
            disabled.close()
            await disabled.wait_closed()

    async def test_get_effects_shape_and_presets(self):
        status, data = await self.json_request("GET", "/v1/effects")
        self.assertEqual(status, 200)
        self.assertEqual(
            data,
            {
                "effects": [],
                "active": None,
                "presets": [],
                "modes": ["rainbow", "pulse", "strobe"],
                "baseline_known": False,
            },
        )
        self.store.save(
            [{"name": "Night", "lights": {"Desk": {"color": "#ffa94d", "brightness": 30}}}]
        )
        await self.service.apply("Desk", "power", "on")
        _, data = await self.json_request("GET", "/v1/effects")
        self.assertEqual(data["presets"], ["Night"])
        self.assertTrue(data["baseline_known"])

    async def test_idempotent_put_does_no_writes(self):
        body = {"kind": "scene", "scene": "#ff0000"}
        status, data = await self.json_request("PUT", "/v1/effects/alarm", body)
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(data["ok"], True)
        writes = self.total_writes()
        self.assertGreater(writes, 0)
        status, data = await self.json_request("PUT", "/v1/effects/alarm", body)
        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True, "changed": False})
        # An omitted `after` is the default `baseline`, so it is the same spec.
        status, data = await self.json_request(
            "PUT", "/v1/effects/alarm", {**body, "after": "baseline"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True, "changed": False})
        self.assertEqual(self.total_writes(), writes)
        _, listing = await self.json_request("GET", "/v1/effects")
        self.assertEqual(len(listing["effects"]), 1)
        self.assertEqual(listing["effects"][0]["owner"], "alarm")
        self.assertEqual(listing["effects"][0]["after"], "baseline")

    async def test_sunrise_resumes_partway_from_wall_clock(self):
        start, end = 1000.0, 1600.0
        self.now[0] = 1300.0  # 50% -> #c83c00
        body = {"kind": "sunrise", "start": start, "end": end}
        status, data = await self.json_request("PUT", "/v1/effects/alarm", body)
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(
            self.hexes_for(DESK),
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#c83c00"),
                self.expected("lotus", "brightness", "100", "#c83c00"),
            ],
        )
        self.assertEqual(
            self.hexes_for(SHELF),
            [
                self.expected("happy", "power", "on"),
                self.expected("happy", "color", "#c83c00"),
                self.expected("happy", "brightness", "100", "#c83c00"),
            ],
        )
        # Idempotent re-PUT while the ramp is active does not write or restart.
        writes = self.total_writes()
        status, data = await self.json_request("PUT", "/v1/effects/alarm", body)
        self.assertEqual(data, {"ok": True, "changed": False})
        self.assertEqual(self.total_writes(), writes)

        delay, future = await self.sleeper.next()
        self.assertEqual(delay, 5.0)
        # Advance to (1400-1000)/600 = 2/3 and let the step run.
        await self.sleeper.release(future, advance=100.0, clock=self.now)
        delay2, future2 = await self.sleeper.next()
        self.assertEqual(delay2, 5.0)
        want = sunrise_color(400.0 / 600.0)
        self.assertEqual(
            self.hexes_for(DESK)[-1],
            self.expected("lotus", "color", want),
        )
        self.assertEqual(
            self.hexes_for(SHELF)[-1],
            self.expected("happy", "color", want),
        )
        await self.sleeper.release(future2, advance=0.0)

    async def test_sunrise_end_holds_warm_white(self):
        self.now[0] = 1000.0
        body = {"kind": "sunrise", "start": 1000.0, "end": 1060.0}
        status, data = await self.json_request("PUT", "/v1/effects/alarm", body)
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, 5.0)
        await self.sleeper.release(future, advance=70.0, clock=self.now)
        self.assertTrue(await self.wait_for(lambda: self.engine._task is None))
        self.assertEqual(
            self.hexes_for(DESK)[-1],
            self.expected("lotus", "color", "#ffd6a0"),
        )
        self.assertEqual(
            self.hexes_for(SHELF)[-1],
            self.expected("happy", "color", "#ffd6a0"),
        )
        # Brightness 100 was sent once at ramp start, not repeated on every step.
        desk_brightness = [
            h for h in self.hexes_for(DESK) if h == self.expected("lotus", "brightness", "100")
        ]
        self.assertEqual(len(desk_brightness), 1)
        writes = self.total_writes()
        self.now[0] += 500
        await asyncio.sleep(0.02)
        self.assertEqual(self.total_writes(), writes)
        self.assertTrue(self.sleeper.requests.empty())
        # The effect stays stored and active while holding.
        _, listing = await self.json_request("GET", "/v1/effects")
        self.assertEqual(listing["active"], "alarm")

    async def test_sunrise_started_after_end_writes_end_and_holds(self):
        self.now[0] = 3000.0
        body = {"kind": "sunrise", "start": 1000.0, "end": 1600.0}
        status, data = await self.json_request("PUT", "/v1/effects/alarm", body)
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        await asyncio.sleep(0.01)
        self.assertTrue(self.sleeper.requests.empty())
        self.assertEqual(
            self.hexes_for(DESK),
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#ffd6a0"),
                self.expected("lotus", "brightness", "100"),
            ],
        )

    async def test_sunrise_skips_a_step_with_the_same_colour(self):
        # A two-hour ramp moves slowly enough that the first 5 s step rounds
        # to the same dim warm red and must not write again.
        self.now[0] = 1000.0
        body = {"kind": "sunrise", "start": 1000.0, "end": 8200.0}
        await self.json_request("PUT", "/v1/effects/alarm", body)
        writes = self.total_writes()
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, 5.0)
        await self.sleeper.release(future, advance=5.0, clock=self.now)
        delay2, future2 = await self.sleeper.next()
        self.assertEqual(delay2, 5.0)
        self.assertEqual(self.total_writes(), writes)
        await self.sleeper.release(future2)

    async def test_stack_reapplies_previous_effect_on_delete(self):
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ff0000"}
        )
        await self.json_request(
            "PUT", "/v1/effects/overlay", {"kind": "scene", "scene": "#00ff00"}
        )
        _, listing = await self.json_request("GET", "/v1/effects")
        self.assertEqual([e["owner"] for e in listing["effects"]], ["alarm", "overlay"])
        self.assertEqual(listing["active"], "overlay")
        before = len(self.hexes_for(DESK))
        status, data = await self.json_request("DELETE", "/v1/effects/overlay")
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        desk = self.hexes_for(DESK)
        self.assertEqual(len(desk), before + 2)
        self.assertEqual(desk[-2], self.expected("lotus", "power", "on"))
        self.assertEqual(desk[-1], self.expected("lotus", "color", "#ff0000"))
        _, listing = await self.json_request("GET", "/v1/effects")
        self.assertEqual(listing["active"], "alarm")
        self.assertEqual([e["owner"] for e in listing["effects"]], ["alarm"])
        # Removing a missing owner is a no-op.
        writes = self.total_writes()
        status, data = await self.json_request("DELETE", "/v1/effects/missing")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True, "changed": False})
        self.assertEqual(self.total_writes(), writes)
        # Removing the active effect with keep leaves the lights as they are.
        status, data = await self.json_request("DELETE", "/v1/effects/alarm?restore=keep")
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(self.total_writes(), writes)
        _, listing = await self.json_request("GET", "/v1/effects")
        self.assertEqual(listing["effects"], [])
        self.assertIsNone(listing["active"])

    async def test_restore_baseline_and_unknown_light_off(self):
        # User commands through the service record the baseline.
        await self.service.apply("Desk", "color", "#123456")
        await self.service.apply("Desk", "brightness", "40")
        self.assertTrue((Path(self.tmp.name) / "baseline.json").exists())
        loaded = BaselineStore(Path(self.tmp.name) / "baseline.json")
        self.assertEqual(loaded.get(DESK), {"color": "#123456", "brightness": 40})
        self.assertIsNone(loaded.get(SHELF))

        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ffffff"}
        )
        before_desk = len(self.hexes_for(DESK))
        before_shelf = len(self.hexes_for(SHELF))
        status, data = await self.json_request("DELETE", "/v1/effects/alarm")
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        desk = self.hexes_for(DESK)[before_desk:]
        self.assertEqual(
            desk,
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#123456"),
                self.expected("lotus", "brightness", "40", "#123456"),
            ],
        )
        shelf = self.hexes_for(SHELF)[before_shelf:]
        self.assertEqual(shelf, [self.expected("happy", "power", "off")])

    async def test_restore_baseline_unknown_switches_off(self):
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ffffff"}
        )
        before_desk = len(self.hexes_for(DESK))
        before_shelf = len(self.hexes_for(SHELF))
        status, data = await self.json_request("DELETE", "/v1/effects/alarm?restore=baseline")
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(
            self.hexes_for(DESK)[before_desk:],
            [self.expected("lotus", "power", "off")],
        )
        self.assertEqual(
            self.hexes_for(SHELF)[before_shelf:],
            [self.expected("happy", "power", "off")],
        )

    async def test_restore_keep_and_preset(self):
        self.store.save(
            [
                {
                    "name": "Night",
                    "lights": {
                        "Desk": {"color": "#ffa94d", "brightness": 30},
                        "Shelf": {"power": "off"},
                    },
                }
            ]
        )
        await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "scene", "scene": "#ffffff", "after": "keep"},
        )
        writes = self.total_writes()
        await self.json_request("DELETE", "/v1/effects/alarm")
        self.assertEqual(self.total_writes(), writes)

        await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "scene", "scene": "#ffffff", "after": "preset:Night"},
        )
        before_desk = len(self.hexes_for(DESK))
        before_shelf = len(self.hexes_for(SHELF))
        await self.json_request("DELETE", "/v1/effects/alarm")
        self.assertEqual(
            self.hexes_for(DESK)[before_desk:],
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#ffa94d"),
                self.expected("lotus", "brightness", "30", "#ffa94d"),
            ],
        )
        self.assertEqual(
            self.hexes_for(SHELF)[before_shelf:],
            [self.expected("happy", "power", "off")],
        )

        await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "scene", "scene": "#ffffff", "after": "keep"},
        )
        before_desk = len(self.hexes_for(DESK))
        before_shelf = len(self.hexes_for(SHELF))
        await self.json_request("DELETE", "/v1/effects/alarm?restore=preset:Night")
        self.assertEqual(
            self.hexes_for(DESK)[before_desk:],
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#ffa94d"),
                self.expected("lotus", "brightness", "30", "#ffa94d"),
            ],
        )
        self.assertEqual(
            self.hexes_for(SHELF)[before_shelf:],
            [self.expected("happy", "power", "off")],
        )

    async def test_scene_modes_preset_and_sunrise_end(self):
        self.store.save(
            [{"name": "Night", "lights": {"Desk": {"power": "off"}}}]
        )
        await self.json_request("PUT", "/v1/effects/mode", {"kind": "scene", "scene": "pulse"})
        self.assertEqual(
            self.hexes_for(DESK),
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "mode", "pulse"),
            ],
        )
        await self.json_request("PUT", "/v1/effects/preset", {"kind": "scene", "scene": "preset:Night"})
        self.assertEqual(
            self.hexes_for(DESK)[-1:],
            [self.expected("lotus", "power", "off")],
        )
        await self.json_request(
            "PUT", "/v1/effects/sunrise-end", {"kind": "scene", "scene": "sunrise-end"}
        )
        self.assertEqual(
            self.hexes_for(DESK)[-3:],
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#ffd6a0"),
                self.expected("lotus", "brightness", "100"),
            ],
        )

    async def test_user_command_cancels_effects_and_updates_baseline(self):
        await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "sunrise", "start": 1000.0, "end": 1600.0},
        )
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, 5.0)
        # A lights_set MCP call is a user command: it wins over the ramp.
        status, body = await self.request(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "lights_set",
                    "arguments": {"device": "Desk", "operation": "color", "value": "#abcdef"},
                },
            },
        )
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["result"]["isError"])
        _, listing = await self.json_request("GET", "/v1/effects")
        self.assertEqual(listing["effects"], [])
        self.assertIsNone(listing["active"])
        self.assertTrue(listing["baseline_known"])
        writes = self.total_writes()
        self.now[0] += 1000.0
        if not future.done():
            future.set_result(None)
        await asyncio.sleep(0.02)
        self.assertEqual(self.total_writes(), writes)
        self.assertIn(
            self.expected("lotus", "color", "#abcdef"),
            self.hexes_for(DESK),
        )
        # The new user command is the baseline restored after the next effect.
        self.assertTrue(
            self.engine.baseline.get(DESK) and self.engine.baseline.get(DESK)["color"] == "#abcdef"
        )
        before = len(self.hexes_for(DESK))
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ffffff"}
        )
        await self.json_request("DELETE", "/v1/effects/alarm")
        self.assertIn(
            self.expected("lotus", "color", "#abcdef"),
            self.hexes_for(DESK)[before:],
        )

    async def test_web_set_and_preset_cancel_effects_and_update_baseline(self):
        await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "sunrise", "start": 1000.0, "end": 1600.0},
        )
        await self.sleeper.next()
        result = await set_lights(
            self.service, {"device": "Desk", "operation": "color", "value": "#445566"}
        )
        self.assertTrue(result["ok"])
        _, listing = await self.json_request("GET", "/v1/effects")
        self.assertEqual(listing["effects"], [])
        self.assertTrue(listing["baseline_known"])
        self.assertEqual(self.engine.baseline.get(DESK), {"color": "#445566"})

        self.store.save(
            [{"name": "Night", "lights": {"Desk": {"color": "#ffa94d", "brightness": 30}}}]
        )
        await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "sunrise", "start": 1000.0, "end": 1600.0},
        )
        await self.sleeper.next()
        result = await run_preset(self.service, self.store, {"name": "Night"})
        self.assertTrue(result["ok"])
        _, listing = await self.json_request("GET", "/v1/effects")
        self.assertEqual(listing["effects"], [])
        self.assertEqual(
            self.engine.baseline.get(DESK), {"color": "#ffa94d", "brightness": 30}
        )

    async def test_step_interval_slows_while_audio_plays(self):
        self.audio["playing"] = True
        await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "sunrise", "start": 1000.0, "end": 1600.0},
        )
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, 30.0)
        # Audio stops; after the next step the cadence returns to 5 s.
        self.audio["playing"] = False
        await self.sleeper.release(future, advance=30.0, clock=self.now)
        delay2, future2 = await self.sleeper.next()
        self.assertEqual(delay2, 5.0)
        self.assertEqual(
            self.hexes_for(DESK)[-1],
            self.expected("lotus", "color", sunrise_color(30.0 / 600.0)),
        )
        await self.sleeper.release(future2)

    async def test_prepare_connects_holds_links_and_skips_idle_expiry(self):
        self.factory.connect_delay = 0.05
        self.audio["playing"] = True
        started = time.monotonic()
        status, body = await self.request("POST", "/v1/prepare", {"seconds": 120})
        elapsed = time.monotonic() - started
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True})
        self.assertLess(elapsed, 0.05)
        self.assertEqual(self.total_writes(), 0)
        self.assertTrue(
            await self.wait_for(
                lambda: self.sessions.is_connected(DESK) and self.sessions.is_connected(SHELF)
            )
        )
        self.assertEqual(self.total_writes(), 0)
        # Idle longer than LIGHTS_IDLE_SECONDS but inside the hold: keep links.
        self.mono[0] += 61.0
        await self.sessions.expire()
        self.assertTrue(self.sessions.is_connected(DESK))
        self.assertTrue(self.sessions.is_connected(SHELF))
        # Once the hold ends, normal idle expiry applies.
        self.mono[0] += 60.0
        await self.sessions.expire()
        self.assertFalse(self.sessions.is_connected(DESK))
        self.assertFalse(self.sessions.is_connected(SHELF))
        self.assertEqual(
            sum(c.disconnects for c in self.factory.clients),
            2,
        )

    async def test_prepare_preempts_a_background_keepalive_connect(self):
        stuck = DESK
        healthy = SHELF

        def factory(address, timeout=10):
            client = FakeClient(address, timeout)
            if address == stuck:
                client.connect_delay = 5
            return client

        sessions = BleSessions(client_factory=factory, idle_s=0)
        keepalive = asyncio.create_task(sessions.maintain([stuck], interval=0.01))
        try:
            self.assertTrue(
                await self.wait_for(lambda: sessions._background is not None)
            )
            started = time.monotonic()
            await sessions.hold([healthy], 30)
            self.assertTrue(await self.wait_for(lambda: sessions.is_connected(healthy)))
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            keepalive.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await keepalive
            await sessions.close_all()

    async def test_bad_owner_preset_and_input_are_400(self):
        bad_puts = [
            ("/v1/effects/Bad_Owner", {"kind": "scene", "scene": "#ff0000"}),
            ("/v1/effects/-alarm", {"kind": "scene", "scene": "#ff0000"}),
            ("/v1/effects/" + "a" * 65, {"kind": "scene", "scene": "#ff0000"}),
            ("/v1/effects/alarm", {"kind": "scene", "scene": "preset:Missing"}),
            ("/v1/effects/alarm", {"kind": "scene", "scene": "#gggggg"}),
            ("/v1/effects/alarm", {"kind": "scene", "scene": "disco"}),
            ("/v1/effects/alarm", {"kind": "scene", "scene": "pulse", "after": "preset:Missing"}),
            ("/v1/effects/alarm", {"kind": "scene", "scene": "pulse", "after": "bogus"}),
            ("/v1/effects/alarm", {"kind": "sunrise", "start": 0, "end": 30}),
            ("/v1/effects/alarm", {"kind": "sunrise", "start": 0, "end": 8000}),
            ("/v1/effects/alarm", {"kind": "sunrise", "start": "0", "end": 600}),
            ("/v1/effects/alarm", {"kind": "other"}),
            ("/v1/effects/alarm", {"kind": "scene"}),
            ("/v1/effects/alarm", {"kind": "scene", "scene": "pulse", "extra": 1}),
            ("/v1/effects/alarm", []),
        ]
        for path, body in bad_puts:
            with self.subTest(path=path, body=body):
                status, payload = await self.json_request("PUT", path, body)
                self.assertEqual(status, 400)
                self.assertIn("error", payload)
        # Malformed JSON is bad input too.
        status, payload = await self.json_request("PUT", "/v1/effects/alarm", b"{nope")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)
        # Bad restore query values.
        for query in ("restore=bogus", "restore=preset:Missing", "restore="):
            status, payload = await self.json_request("DELETE", f"/v1/effects/alarm?{query}")
            self.assertEqual(status, 400)
            self.assertIn("error", payload)
        # Bad prepare seconds.
        for body in ({}, {"seconds": 0}, {"seconds": 601}, {"seconds": "10"}, {"seconds": None}):
            status, payload = await self.json_request("POST", "/v1/prepare", body)
            self.assertEqual(status, 400)
            self.assertIn("error", payload)
        # Bad owner delete.
        status, payload = await self.json_request("DELETE", "/v1/effects/Bad_Owner")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)
        self.assertEqual(self.total_writes(), 0)

    async def test_user_command_racing_put_leaves_no_orphan_driver(self):
        await self.json_request(
            "PUT",
            "/v1/effects/old",
            {"kind": "sunrise", "start": 1000.0, "end": 1600.0},
        )
        await self.sleeper.next()

        async def user_command():
            await asyncio.sleep(0)
            return await self.service.apply("Desk", "color", "#00ff00")

        put_task = asyncio.create_task(
            self.engine.put(
                "new", {"kind": "sunrise", "start": 1000.0, "end": 1600.0}
            )
        )
        user_task = asyncio.create_task(user_command())
        result = await asyncio.wait_for(put_task, 1.0)
        await asyncio.wait_for(user_task, 1.0)
        self.assertTrue(result["changed"])
        self.assertEqual(self.engine.snapshot()["effects"], [])
        self.assertIsNone(self.engine.active)
        self.assertIsNone(self.engine._task)
        self.assertIsNone(self.engine._restore_task)
        self.assertEqual(self.engine._touched, set())
        writes = self.total_writes()
        self.now[0] = 1700.0
        while not self.sleeper.requests.empty():
            _, future = await self.sleeper.next()
            if not future.done():
                future.set_result(None)
        await asyncio.sleep(0.05)
        self.assertEqual(self.total_writes(), writes)
        self.assertIn(
            self.expected("lotus", "color", "#00ff00"), self.hexes_for(DESK)
        )
        status, data = await self.json_request("DELETE", "/v1/effects/new")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True, "changed": False})

    async def test_user_command_racing_delete_does_not_clobber_it(self):
        await self.service.apply("Desk", "color", "#ff0000")
        await self.service.apply("Desk", "brightness", "10")
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ffffff"}
        )
        desk_client = [c for c in self.factory.clients if c.address == DESK][-1]
        gate = asyncio.Event()
        desk_client.write_gate = gate
        desk_client.write_started = asyncio.Event()
        delete_task = asyncio.create_task(self.engine.delete("alarm"))
        await asyncio.wait_for(desk_client.write_started.wait(), 1.0)
        user_task = asyncio.create_task(
            self.service.apply("Desk", "power", "off")
        )
        delete_result = await asyncio.wait_for(delete_task, 1.0)
        user_result = await asyncio.wait_for(user_task, 1.0)
        self.assertEqual(user_result, "Light command sent.")
        self.assertTrue(delete_result["changed"])
        self.assertEqual(self.engine.snapshot()["effects"], [])
        self.assertEqual(self.engine._specs, {})
        self.assertEqual(self.engine._stack, [])
        self.assertEqual(self.engine._touched, set())
        self.assertIsNone(self.engine._restore_task)
        self.assertEqual(self.engine.baseline.get(DESK), {"power": "off"})
        gate.set()
        await asyncio.sleep(0.05)
        desk_hexes = self.hexes_for(DESK)
        self.assertEqual(desk_hexes[-1], self.expected("lotus", "power", "off"))
        self.assertNotIn(
            self.expected("lotus", "color", "#ff0000"), desk_hexes[-2:]
        )

    async def test_put_and_delete_return_within_limit_with_slow_controller(self):
        gate = asyncio.Event()
        self.factory.write_gate = gate
        with unittest.mock.patch("lights.effects.PUT_WAIT_SECONDS", 0.2):
            started = time.monotonic()
            status, data = await self.json_request(
                "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ff0000"}
            )
            elapsed = time.monotonic() - started
            self.assertEqual(status, 200)
            self.assertTrue(data["changed"])
            self.assertEqual(data["text"], "Effect started.")
            self.assertLess(elapsed, 1.0)
            gate.set()
            self.assertTrue(await self.wait_for(lambda: self.engine._task is None))

        await self.service.apply("Desk", "color", "#00ff00")
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ffffff"}
        )
        self.assertTrue(await self.wait_for(lambda: self.engine._task is None))
        gate2 = asyncio.Event()
        for client in self.factory.clients:
            client.write_gate = gate2
        self.factory.write_gate = gate2
        with unittest.mock.patch("lights.effects.PUT_WAIT_SECONDS", 0.2):
            started = time.monotonic()
            status, data = await self.json_request("DELETE", "/v1/effects/alarm")
            elapsed = time.monotonic() - started
            self.assertEqual(status, 200)
            self.assertTrue(data["changed"])
            self.assertEqual(data["text"], "Restoring.")
            self.assertLess(elapsed, 1.0)
            self.assertIsNotNone(self.engine._restore_task)
            gate2.set()
            self.assertTrue(
                await self.wait_for(lambda: self.engine._restore_task is None)
            )

    async def test_no_connect_write_fails_without_dialing(self):
        sessions = BleSessions(client_factory=self.factory, pace=0)
        with self.assertRaises(OSError):
            await sessions.write(DESK, "char", b"x", connect=False)
        self.assertEqual(self.factory.clients, [])

    async def test_ramp_step_failing_connected_link_does_not_reconnect(self):
        await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "sunrise", "start": 1000.0, "end": 1060.0},
        )
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, 5.0)
        desk_clients = [c for c in self.factory.clients if c.address == DESK]
        self.assertEqual(len(desk_clients), 1)
        before = len(self.hexes_for(DESK))
        desk_clients[0].fail_next_writes = 1
        await self.sleeper.release(future, advance=15.0, clock=self.now)
        self.assertTrue(
            await self.wait_for(lambda: not self.sessions.is_connected(DESK))
        )
        self.assertEqual(
            len([c for c in self.factory.clients if c.address == DESK]), 1
        )
        self.assertEqual(len(self.hexes_for(DESK)), before)
        delay2, future2 = await self.sleeper.next()
        self.assertEqual(delay2, 5.0)
        await self.sleeper.release(future2, advance=5.0, clock=self.now)
        await asyncio.sleep(0.05)
        self.assertEqual(
            len([c for c in self.factory.clients if c.address == DESK]), 1
        )
        self.assertEqual(len(self.hexes_for(DESK)), before)

    async def test_failed_scene_ops_do_not_queue_or_deliver_after_delete(self):
        await self.service.apply("Desk", "power", "on")
        await self.sessions.close(DESK)
        await self.sessions.close(SHELF)
        self.factory.fail_connects = 10
        status, data = await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ff0000"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(self.service._pending, {})
        self.factory.fail_connects = 0
        status, data = await self.json_request("DELETE", "/v1/effects/alarm")
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(self.service._pending, {})
        for item in self.service.devices:
            await self.service._deliver(item)
        self.assertEqual(self.service._pending, {})
        self.assertNotIn(
            self.expected("lotus", "color", "#ff0000"), self.hexes_for(DESK)
        )
        self.assertNotIn(
            self.expected("happy", "color", "#ff0000"), self.hexes_for(SHELF)
        )

    async def test_failed_restore_does_not_queue_retry(self):
        await self.service.apply("Desk", "color", "#ff0000")
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ffffff"}
        )
        before = len(self.hexes_for(DESK))
        await self.sessions.close(DESK)
        self.factory.fail_connects = 10
        status, data = await self.json_request("DELETE", "/v1/effects/alarm")
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(self.service._pending, {})
        self.factory.fail_connects = 0
        for item in self.service.devices:
            await self.service._deliver(item)
        self.assertEqual(self.service._pending, {})
        self.assertEqual(self.hexes_for(DESK)[before:], [])

    async def test_user_pending_retry_survives_effect_replace_and_delete(self):
        await self.service.apply("Desk", "color", "#111111")
        await self.sessions.close(DESK)
        self.factory.fail_connects = 3
        with self.assertRaises(Exception):
            await self.service.apply("Desk", "color", "#222222")
        self.assertIn(DESK, self.service._pending)
        self.factory.fail_connects = 10
        await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "scene", "scene": "#ff0000", "after": "keep"},
        )
        self.assertIn(DESK, self.service._pending)
        status, data = await self.json_request("DELETE", "/v1/effects/alarm")
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertIn(DESK, self.service._pending)
        self.assertEqual(
            self.service._pending[DESK].ops.get("color"), "#222222"
        )

    async def test_brightness_only_baseline_powers_on(self):
        await self.service.apply("Desk", "brightness", "40")
        self.assertEqual(self.engine.baseline.get(DESK), {"brightness": 40})
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ffffff"}
        )
        before = len(self.hexes_for(DESK))
        status, data = await self.json_request("DELETE", "/v1/effects/alarm")
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(
            self.hexes_for(DESK)[before:],
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "brightness", "40"),
            ],
        )

    async def test_subset_touched_restore_in_mixed_openrgb_ble_setup(self):
        FakeOpenRgbClient.calls = []
        openrgb_json = json.dumps(
            [
                {
                    "host": "100.64.0.2",
                    "port": 6742,
                    "name": "PC case",
                    "controller": "ASRock",
                }
            ]
        )
        service = LightService(
            parse_devices(DEVICES) + parse_openrgb(openrgb_json), self.sessions
        )
        with unittest.mock.patch("lights.service.openrgb.Client", FakeOpenRgbClient):
            engine = EffectEngine(
                service,
                self.store,
                Path(self.tmp.name) / "mixed-baseline.json",
                clock=lambda: self.now[0],
                sleep=self.sleeper.sleep,
            )
            try:
                await service.apply("", "color", "#112233")
                self.assertEqual(len(FakeOpenRgbClient.calls), 1)
                FakeOpenRgbClient.calls.clear()
                shelf_client = [
                    c for c in self.factory.clients if c.address == SHELF
                ][-1]
                shelf_client.fail_next_writes = 1
                self.factory.fail_writes = 2
                data = await engine.put(
                    "alarm", {"kind": "scene", "scene": "#ffffff"}
                )
                self.assertTrue(data["changed"])
                self.factory.fail_writes = 0
                self.assertEqual(engine._touched, {DESK})
                self.assertEqual(FakeOpenRgbClient.calls, [])
                shelf_before = self.hexes_for(SHELF)
                desk_before = len(self.hexes_for(DESK))
                data = await engine.delete("alarm")
                self.assertTrue(data["changed"])
                self.assertEqual(engine._touched, set())
                self.assertEqual(self.hexes_for(SHELF), shelf_before)
                self.assertEqual(FakeOpenRgbClient.calls, [])
                self.assertEqual(
                    self.hexes_for(DESK)[desk_before:],
                    [
                        self.expected("lotus", "power", "on"),
                        self.expected("lotus", "color", "#112233"),
                    ],
                )
                self.store.save(
                    [
                        {
                            "name": "Both",
                            "lights": {
                                "Desk": {"color": "#00ff00", "brightness": 50},
                                "PC case": {"color": "#0000ff", "brightness": 80},
                            },
                        }
                    ]
                )
                data = await engine.put(
                    "preset", {"kind": "scene", "scene": "preset:Both"}
                )
                self.assertTrue(data["changed"])
                self.assertIn(DESK, engine._touched)
                self.assertNotIn(SHELF, engine._touched)
                self.assertIn(service.devices[-1].address, engine._touched)
                self.assertGreaterEqual(len(FakeOpenRgbClient.calls), 1)
                FakeOpenRgbClient.calls.clear()
                data = await engine.delete("preset")
                self.assertTrue(data["changed"])
                self.assertEqual(self.hexes_for(SHELF), shelf_before)
                self.assertEqual(
                    FakeOpenRgbClient.calls[-1],
                    ("100.64.0.2", 6742, "ASRock", (0x11, 0x22, 0x33)),
                )
            finally:
                await engine.close()

    async def test_scene_catch_up_waits_for_down_light_to_reconnect(self):
        await self.connect_light(SHELF)
        self.factory.fail_connects = 3
        status, data = await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ff0000"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        # The connected light gets the scene at once.
        self.assertEqual(
            self.hexes_for(SHELF),
            [
                self.expected("happy", "power", "on"),
                self.expected("happy", "color", "#ff0000"),
            ],
        )
        self.assertEqual(self.hexes_for(DESK), [])
        desk_clients = len([c for c in self.factory.clients if c.address == DESK])

        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        await self.sleeper.release(future)
        delay2, future2 = await self.sleeper.next()
        self.assertEqual(delay2, CATCH_UP_POLL_SECONDS)
        # Polling a disconnected light never dials it.
        self.assertEqual(
            len([c for c in self.factory.clients if c.address == DESK]), desk_clients
        )
        self.assertEqual(self.hexes_for(DESK), [])

        await self.connect_light(DESK)
        connected = len([c for c in self.factory.clients if c.address == DESK])
        await self.sleeper.release(future2)
        self.assertTrue(await self.wait_for(lambda: len(self.hexes_for(DESK)) == 2))
        self.assertEqual(
            self.hexes_for(DESK),
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#ff0000"),
            ],
        )
        # Catch-up wrote on the keepalive link without dialing again.
        self.assertEqual(
            len([c for c in self.factory.clients if c.address == DESK]), connected
        )
        self.assertTrue(await self.wait_for(lambda: self.engine._task is None))

    async def test_sunrise_catches_up_light_that_missed_ramp_start(self):
        await self.connect_light(SHELF)
        self.factory.fail_connects = 3
        self.now[0] = 1000.0
        status, data = await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "sunrise", "start": 1000.0, "end": 1600.0},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(data["text"], "Sunrise ramp started; 1 light(s) failed.")
        self.assertEqual(self.hexes_for(DESK), [])
        start = sunrise_color(0.0)
        self.assertEqual(
            self.hexes_for(SHELF),
            [
                self.expected("happy", "power", "on"),
                self.expected("happy", "color", start),
                self.expected("happy", "brightness", "100", start),
            ],
        )

        delay, future = await self.sleeper.next()
        self.assertEqual(delay, 5.0)
        await self.connect_light(DESK)
        await self.sleeper.release(future, advance=100.0, clock=self.now)
        want = sunrise_color(100.0 / 600.0)
        self.assertTrue(await self.wait_for(lambda: len(self.hexes_for(DESK)) == 3))
        # The missed ramp start includes power and brightness, not just colour.
        self.assertEqual(
            self.hexes_for(DESK),
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", want),
                self.expected("lotus", "brightness", "100", want),
            ],
        )
        self.assertEqual(
            self.hexes_for(SHELF)[-1],
            self.expected("happy", "color", want),
        )

        delay2, future2 = await self.sleeper.next()
        self.assertEqual(delay2, 5.0)
        await self.sleeper.release(future2, advance=5.0, clock=self.now)
        want2 = sunrise_color(105.0 / 600.0)
        self.assertTrue(await self.wait_for(lambda: len(self.hexes_for(DESK)) == 4))
        # Normal colour steps follow without repeating power or brightness.
        self.assertEqual(
            self.hexes_for(DESK)[-1],
            self.expected("lotus", "color", want2),
        )
        self.assertEqual(
            len(
                [
                    h
                    for h in self.hexes_for(DESK)
                    if h == self.expected("lotus", "brightness", "100")
                ]
            ),
            1,
        )
        self.assertEqual(
            len(
                [
                    h
                    for h in self.hexes_for(DESK)
                    if h == self.expected("lotus", "power", "on")
                ]
            ),
            1,
        )

    async def test_sunrise_end_catches_up_light_that_reconnects_late(self):
        await self.connect_light(SHELF)
        self.factory.fail_connects = 3
        self.now[0] = 1000.0
        status, data = await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "sunrise", "start": 1000.0, "end": 1060.0},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, 5.0)
        await self.sleeper.release(future, advance=70.0, clock=self.now)
        self.assertTrue(
            await self.wait_for(
                lambda: self.hexes_for(SHELF)[-1:]
                == [self.expected("happy", "color", "#ffd6a0")]
            )
        )
        self.assertEqual(self.hexes_for(DESK), [])
        delay2, future2 = await self.sleeper.next()
        self.assertEqual(delay2, CATCH_UP_POLL_SECONDS)
        await self.sleeper.release(future2)
        self.assertEqual(self.hexes_for(DESK), [])

        await self.connect_light(DESK)
        delay3, future3 = await self.sleeper.next()
        self.assertEqual(delay3, CATCH_UP_POLL_SECONDS)
        await self.sleeper.release(future3)
        self.assertTrue(await self.wait_for(lambda: len(self.hexes_for(DESK)) == 3))
        self.assertEqual(
            self.hexes_for(DESK),
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#ffd6a0"),
                self.expected("lotus", "brightness", "100", "#ffd6a0"),
            ],
        )
        self.assertTrue(await self.wait_for(lambda: self.engine._task is None))

    async def test_restore_catch_up_delivers_baseline_to_failed_light(self):
        await self.service.apply("Desk", "color", "#123456")
        await self.service.apply("Desk", "brightness", "40")
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ffffff"}
        )
        await self.sessions.close(DESK)
        self.factory.fail_connects = 3
        before = len(self.hexes_for(DESK))
        status, data = await self.json_request("DELETE", "/v1/effects/alarm")
        self.assertEqual(status, 200)
        self.assertEqual(data["text"], "Baseline restored for 1 of 2 lights.")
        self.assertEqual(len(self.hexes_for(DESK)), before)
        self.assertEqual(
            self.hexes_for(SHELF)[-1:], [self.expected("happy", "power", "off")]
        )
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        await self.connect_light(DESK)
        await self.sleeper.release(future)
        self.assertTrue(
            await self.wait_for(lambda: len(self.hexes_for(DESK)) == before + 3)
        )
        self.assertEqual(
            self.hexes_for(DESK)[before:],
            [
                # Powered on first: an effect may have left the light off.
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#123456"),
                self.expected("lotus", "brightness", "40", "#123456"),
            ],
        )
        self.assertTrue(await self.wait_for(lambda: not self.engine._catch_ups))

    async def test_restore_catch_up_stops_after_user_command(self):
        await self.service.apply("Desk", "color", "#123456")
        await self.service.apply("Desk", "brightness", "40")
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ffffff"}
        )
        await self.sessions.close(DESK)
        self.factory.fail_connects = 3
        status, data = await self.json_request("DELETE", "/v1/effects/alarm")
        self.assertEqual(status, 200)
        self.assertEqual(data["text"], "Baseline restored for 1 of 2 lights.")
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        desk_before = self.hexes_for(DESK)
        await self.service.apply("Shelf", "color", "#000000")
        self.assertIn(
            self.expected("happy", "color", "#000000"), self.hexes_for(SHELF)
        )
        await self.connect_light(DESK)
        await self.sleeper.release(future)
        self.assertTrue(await self.wait_for(lambda: not self.engine._catch_ups))
        await asyncio.sleep(0.05)
        self.assertEqual(self.hexes_for(DESK), desk_before)
        self.assertTrue(self.sleeper.requests.empty())

    async def test_delete_scene_stops_catch_up(self):
        await self.connect_light(SHELF)
        self.factory.fail_connects = 3
        status, data = await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ff0000"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        status, data = await self.json_request(
            "DELETE", "/v1/effects/alarm?restore=keep"
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(data["text"], "Lights kept.")
        self.assertTrue(await self.wait_for(lambda: self.engine._task is None))
        await self.connect_light(DESK)
        if not future.done():
            future.set_result(None)
        await asyncio.sleep(0.05)
        self.assertEqual(self.hexes_for(DESK), [])
        self.assertTrue(self.sleeper.requests.empty())

    async def test_replace_scene_stops_old_catch_up(self):
        await self.connect_light(SHELF)
        self.factory.fail_connects = 3
        status, data = await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ff0000"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        self.factory.fail_connects = 3
        status, data = await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#00ff00"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertTrue(future.cancelled())
        self.assertEqual(
            self.hexes_for(SHELF)[-2:],
            [
                self.expected("happy", "power", "on"),
                self.expected("happy", "color", "#00ff00"),
            ],
        )
        delay2, future2 = await self.sleeper.next()
        self.assertEqual(delay2, CATCH_UP_POLL_SECONDS)
        await self.connect_light(DESK)
        await self.sleeper.release(future2)
        self.assertTrue(await self.wait_for(lambda: len(self.hexes_for(DESK)) == 2))
        self.assertEqual(
            self.hexes_for(DESK),
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#00ff00"),
            ],
        )
        self.assertNotIn(
            self.expected("lotus", "color", "#ff0000"), self.hexes_for(DESK)
        )
        self.assertTrue(await self.wait_for(lambda: self.engine._task is None))

    async def test_catch_up_gives_up_after_catch_up_seconds(self):
        await self.connect_light(SHELF)
        self.factory.fail_connects = 3
        status, data = await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ff0000"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        # Still inside the window: it keeps polling.
        await self.sleeper.release(
            future, advance=CATCH_UP_SECONDS - 1.0, clock=self.now
        )
        delay2, future2 = await self.sleeper.next()
        self.assertEqual(delay2, CATCH_UP_POLL_SECONDS)
        # Past the deadline it stops polling and never writes later.
        await self.sleeper.release(future2, advance=2.0, clock=self.now)
        self.assertTrue(await self.wait_for(lambda: self.engine._task is None))
        self.assertTrue(self.sleeper.requests.empty())
        await self.connect_light(DESK)
        await asyncio.sleep(0.05)
        self.assertEqual(self.hexes_for(DESK), [])

    async def test_catch_up_does_not_write_after_deadline(self):
        await self.connect_light(SHELF)
        self.factory.fail_connects = 3
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ff0000"}
        )
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        await self.connect_light(DESK)
        await self.sleeper.release(
            future, advance=CATCH_UP_SECONDS + 1.0, clock=self.now
        )
        await asyncio.sleep(0.05)
        # The deadline passed while the poll slept; it must not write now.
        self.assertEqual(self.hexes_for(DESK), [])

    async def test_preset_scene_catch_up_delivers_missed_light(self):
        self.store.save(
            [
                {
                    "name": "Night",
                    "lights": {
                        "Desk": {"color": "#ffa94d", "brightness": 30},
                        "Shelf": {"color": "#00ff00"},
                    },
                }
            ]
        )
        await self.connect_light(SHELF)
        self.factory.fail_connects = 3
        status, data = await self.json_request(
            "PUT",
            "/v1/effects/alarm",
            {"kind": "scene", "scene": "preset:Night"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(
            self.hexes_for(SHELF)[-3:],
            [
                self.expected("happy", "power", "on"),
                self.expected("happy", "color", "#00ff00"),
                self.expected("happy", "brightness", "100", "#00ff00"),
            ],
        )
        await asyncio.sleep(0.05)
        self.assertFalse(self.sleeper.requests.empty())
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        await self.connect_light(DESK)
        await self.sleeper.release(future)
        self.assertTrue(await self.wait_for(lambda: len(self.hexes_for(DESK)) == 3))
        self.assertEqual(
            self.hexes_for(DESK),
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#ffa94d"),
                self.expected("lotus", "brightness", "30", "#ffa94d"),
            ],
        )

    async def test_close_cancels_pending_scene_catch_up(self):
        await self.connect_light(SHELF)
        self.factory.fail_connects = 3
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ff0000"}
        )
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        await asyncio.wait_for(self.engine.close(), 1.0)
        self.assertTrue(future.cancelled())
        self.assertIsNone(self.engine._task)
        await self.connect_light(DESK)
        await asyncio.sleep(0.05)
        self.assertEqual(self.hexes_for(DESK), [])

    async def test_close_cancels_pending_restore_catch_up(self):
        await self.service.apply("Desk", "color", "#123456")
        await self.service.apply("Desk", "brightness", "40")
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ffffff"}
        )
        await self.sessions.close(DESK)
        self.factory.fail_connects = 3
        status, data = await self.json_request("DELETE", "/v1/effects/alarm")
        self.assertEqual(status, 200)
        self.assertEqual(data["text"], "Baseline restored for 1 of 2 lights.")
        desk_before = self.hexes_for(DESK)
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        tasks = list(self.engine._catch_ups)
        self.assertEqual(len(tasks), 1)
        await asyncio.wait_for(self.engine.close(), 1.0)
        self.assertTrue(tasks[0].cancelled())
        self.assertTrue(future.cancelled())
        await asyncio.sleep(0)
        self.assertEqual(self.engine._catch_ups, set())
        await self.connect_light(DESK)
        await asyncio.sleep(0.05)
        self.assertEqual(self.hexes_for(DESK), desk_before)

    async def test_failed_scene_keeps_earlier_touched_lights_for_restore(self):
        await self.service.apply("Desk", "color", "#123456")
        first = await self.engine.put("alarm", {"kind": "scene", "scene": "#111111"})
        self.assertTrue(first["changed"])
        self.assertEqual(self.engine._touched, {DESK, SHELF})
        await self.sessions.close(DESK)
        await self.sessions.close(SHELF)
        self.factory.fail_connects = 100
        second = await self.engine.put("alarm", {"kind": "scene", "scene": "#222222"})
        self.assertTrue(second["changed"])
        self.assertIn(DESK, self.engine._touched)
        self.assertIn(SHELF, self.engine._touched)
        self.factory.fail_connects = 0
        before = len(self.hexes_for(DESK))
        data = await self.engine.delete("alarm")
        self.assertTrue(data["changed"])
        self.assertIn(
            self.expected("lotus", "color", "#123456"),
            self.hexes_for(DESK)[before:],
        )

    async def test_restore_catch_up_powers_on_before_colour_and_mode(self):
        await self.service.apply("Desk", "color", "#123456")
        await self.service.apply("Shelf", "mode", "pulse")
        self.assertEqual(self.engine.baseline.get(DESK), {"color": "#123456"})
        self.assertEqual(self.engine.baseline.get(SHELF), {"mode": "pulse"})
        await self.engine.put("alarm", {"kind": "scene", "scene": "#ffffff"})
        await self.sessions.close(DESK)
        await self.sessions.close(SHELF)
        self.factory.fail_connects = 10
        before_desk = len(self.hexes_for(DESK))
        before_shelf = len(self.hexes_for(SHELF))
        data = await self.engine.delete("alarm")
        self.assertEqual(data["text"], "Baseline restored for 0 of 2 lights.")
        self.assertEqual(len(self.hexes_for(DESK)), before_desk)
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        self.factory.fail_connects = 0
        await self.connect_light(DESK)
        await self.connect_light(SHELF)
        await self.sleeper.release(future)
        self.assertTrue(await self.wait_for(lambda: not self.engine._catch_ups))
        self.assertEqual(
            self.hexes_for(DESK)[before_desk:],
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#123456"),
            ],
        )
        self.assertEqual(
            self.hexes_for(SHELF)[before_shelf:],
            [
                self.expected("happy", "power", "on"),
                self.expected("happy", "mode", "pulse"),
            ],
        )

    async def test_user_command_cancels_in_flight_restore_catch_up_write(self):
        await self.service.apply("Desk", "color", "#123456")
        await self.engine.put("alarm", {"kind": "scene", "scene": "#ffffff"})
        await self.sessions.close(DESK)
        self.factory.fail_connects = 3
        data = await self.engine.delete("alarm")
        self.assertEqual(data["text"], "Baseline restored for 1 of 2 lights.")
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        self.factory.fail_connects = 0
        await self.connect_light(DESK)
        desk_client = [c for c in self.factory.clients if c.address == DESK][-1]
        gate = asyncio.Event()
        desk_client.write_gate = gate
        desk_client.write_started = asyncio.Event()
        await self.sleeper.release(future)
        await asyncio.wait_for(desk_client.write_started.wait(), 1.0)
        result = await self.service.apply("Shelf", "color", "#00ff00")
        self.assertEqual(result, "Light command sent.")
        await asyncio.sleep(0)
        desk_before = len(self.hexes_for(DESK))
        gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.hexes_for(DESK)), desk_before)
        self.assertTrue(await self.wait_for(lambda: not self.engine._catch_ups))

    async def test_newer_put_cancels_pending_restore_catch_up(self):
        await self.service.apply("Desk", "color", "#123456")
        await self.engine.put("alarm", {"kind": "scene", "scene": "#ffffff"})
        await self.sessions.close(DESK)
        self.factory.fail_connects = 3
        data = await self.engine.delete("alarm")
        self.assertEqual(data["text"], "Baseline restored for 1 of 2 lights.")
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        tasks = list(self.engine._catch_ups)
        self.assertEqual(len(tasks), 1)
        before = len(self.hexes_for(DESK))
        self.factory.fail_connects = 0
        put = await self.engine.put("alarm", {"kind": "scene", "scene": "#00ff00"})
        self.assertTrue(put["changed"])
        self.assertTrue(tasks[0].cancelled())
        self.assertTrue(future.cancelled())
        self.assertTrue(await self.wait_for(lambda: not self.engine._catch_ups))
        self.assertNotIn(
            self.expected("lotus", "color", "#123456"),
            self.hexes_for(DESK)[before:],
        )

    async def test_newer_delete_cancels_pending_restore_catch_up(self):
        await self.service.apply("Desk", "color", "#123456")
        await self.engine.put("alarm", {"kind": "scene", "scene": "#ffffff"})
        await self.sessions.close(DESK)
        self.factory.fail_connects = 3
        text = await self.engine.restore_baseline()
        self.assertEqual(text, "Baseline restored for 1 of 2 lights.")
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        tasks = list(self.engine._catch_ups)
        self.assertEqual(len(tasks), 1)
        before = len(self.hexes_for(DESK))
        data = await self.engine.delete("alarm")
        self.assertTrue(data["changed"])
        self.assertTrue(tasks[0].cancelled())
        self.assertTrue(future.cancelled())
        self.assertTrue(await self.wait_for(lambda: not self.engine._catch_ups))
        await asyncio.sleep(0.05)
        self.assertEqual(self.hexes_for(DESK)[before:], [])

    async def test_deleting_inactive_owner_does_not_cancel_put_of_active_effect(self):
        await self.engine.put("other", {"kind": "scene", "scene": "#111111"})
        desk_client = [c for c in self.factory.clients if c.address == DESK][-1]
        gate = asyncio.Event()
        desk_client.write_gate = gate
        desk_client.write_started = asyncio.Event()
        before = len(self.hexes_for(DESK))
        with unittest.mock.patch("lights.effects.PUT_WAIT_SECONDS", 0.5):
            put_task = asyncio.create_task(
                self.engine.put("alarm", {"kind": "scene", "scene": "#222222"})
            )
            await asyncio.wait_for(desk_client.write_started.wait(), 1.0)
            removed = await self.engine.delete("other")
            self.assertEqual(removed["text"], "Effect removed.")
            gate.set()
            result = await asyncio.wait_for(put_task, 1.0)
        self.assertEqual(result["text"], "Scene sent.")
        self.assertEqual(self.engine.active, "alarm")
        self.assertIn(
            self.expected("lotus", "color", "#222222"),
            self.hexes_for(DESK)[before:],
        )
        self.assertEqual([e["owner"] for e in self.engine.snapshot()["effects"]], ["alarm"])

    async def test_scene_catches_up_light_that_only_got_power_on(self):
        await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#111111"}
        )
        desk_client = [c for c in self.factory.clients if c.address == DESK][-1]
        orig = desk_client.write_gatt_char
        calls = {"n": 0}

        async def patched(characteristic, data, response=False):
            calls["n"] += 1
            if calls["n"] == 2:
                desk_client.connected = False
                self.factory.fail_connects = 100
                raise OSError("synthetic colour fail")
            return await orig(characteristic, data, response)

        desk_client.write_gatt_char = patched
        before = len(self.hexes_for(DESK))
        status, data = await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#222222"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(
            self.hexes_for(DESK)[before:],
            [self.expected("lotus", "power", "on")],
        )
        await asyncio.sleep(0.05)
        self.assertFalse(self.sleeper.requests.empty())
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        self.factory.fail_connects = 0
        await self.connect_light(DESK)
        await self.sleeper.release(future)
        self.assertTrue(
            await self.wait_for(lambda: len(self.hexes_for(DESK)) == before + 3)
        )
        self.assertEqual(
            self.hexes_for(DESK)[before:],
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#222222"),
            ],
        )
        self.assertTrue(await self.wait_for(lambda: self.engine._task is None))

    async def test_preset_ring_scene_catches_up_disconnected_ble_light(self):
        self.store.save(
            [
                {
                    "name": "Ring",
                    "lights": {
                        "Desk": {"color": "#ffa94d", "brightness": 30},
                        "Shelf": {"color": "#00ff00"},
                    },
                }
            ]
        )
        await self.connect_light(SHELF)
        self.factory.fail_connects = 3
        status, data = await self.json_request(
            "PUT",
            "/v1/effects/ring",
            {"kind": "scene", "scene": "preset:Ring"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["changed"])
        self.assertEqual(
            self.hexes_for(SHELF)[-3:],
            [
                self.expected("happy", "power", "on"),
                self.expected("happy", "color", "#00ff00"),
                self.expected("happy", "brightness", "100", "#00ff00"),
            ],
        )
        await asyncio.sleep(0.05)
        self.assertFalse(self.sleeper.requests.empty())
        delay, future = await self.sleeper.next()
        self.assertEqual(delay, CATCH_UP_POLL_SECONDS)
        await self.connect_light(DESK)
        await self.sleeper.release(future)
        self.assertTrue(
            await self.wait_for(lambda: len(self.hexes_for(DESK)) == 3)
        )
        self.assertEqual(
            self.hexes_for(DESK),
            [
                self.expected("lotus", "power", "on"),
                self.expected("lotus", "color", "#ffa94d"),
                self.expected("lotus", "brightness", "30", "#ffa94d"),
            ],
        )

    async def test_preset_scene_with_openrgb_light_still_applies_it(self):
        FakeOpenRgbClient.calls = []
        openrgb_json = json.dumps(
            [
                {
                    "host": "100.64.0.2",
                    "port": 6742,
                    "name": "PC case",
                    "controller": "ASRock",
                }
            ]
        )
        service = LightService(
            parse_devices(DEVICES) + parse_openrgb(openrgb_json), self.sessions
        )
        with unittest.mock.patch("lights.service.openrgb.Client", FakeOpenRgbClient):
            engine = EffectEngine(
                service,
                self.store,
                Path(self.tmp.name) / "mixed-preset-baseline.json",
                clock=lambda: self.now[0],
                sleep=self.sleeper.sleep,
            )
            try:
                self.store.save(
                    [
                        {
                            "name": "Mixed",
                            "lights": {
                                "Desk": {"color": "#00ff00", "brightness": 50},
                                "PC case": {"color": "#0000ff", "brightness": 80},
                            },
                        }
                    ]
                )
                before_desk = len(self.hexes_for(DESK))
                data = await engine.put(
                    "alarm", {"kind": "scene", "scene": "preset:Mixed"}
                )
                self.assertTrue(data["changed"])
                self.assertIn("Preset Mixed sent.", data["text"])
                self.assertEqual(
                    self.hexes_for(DESK)[before_desk:],
                    [
                        self.expected("lotus", "power", "on"),
                        self.expected("lotus", "color", "#00ff00"),
                        self.expected("lotus", "brightness", "50"),
                    ],
                )
                self.assertIn(
                    ("100.64.0.2", 6742, "ASRock", (0x00, 0x00, 0xFF)),
                    FakeOpenRgbClient.calls,
                )
                self.assertIn(service.devices[-1].address, engine._touched)
            finally:
                await engine.close()

    async def test_trailing_newline_and_huge_inputs_are_400(self):
        status, payload = await self.json_request(
            "PUT", "/v1/effects/alarm\n", {"kind": "scene", "scene": "#ff0000"}
        )
        self.assertEqual(status, 400)
        self.assertIn("error", payload)
        status, payload = await self.json_request("DELETE", "/v1/effects/alarm\n")
        self.assertEqual(status, 400)
        self.assertIn("error", payload)
        status, payload = await self.json_request(
            "PUT", "/v1/effects/alarm", {"kind": "scene", "scene": "#ff0000\n"}
        )
        self.assertEqual(status, 400)
        self.assertIn("error", payload)
        huge = b'{"seconds":' + b"9" * 5000 + b"}"
        status, payload = await self.request("POST", "/v1/prepare", huge)
        self.assertEqual(status, 400)
        self.assertIn(b"error", payload)
        deep = b"[" * 5000 + b"]" * 5000
        status, payload = await self.request("POST", "/v1/prepare", deep)
        self.assertEqual(status, 400)
        self.assertIn(b"error", payload)

    def test_baseline_store_is_in_memory_without_state_dir(self):
        store = BaselineStore(None)
        devices = parse_devices(DEVICES)
        store.record([devices[0]], "color", "#ABCDEF")
        self.assertTrue(store)
        self.assertEqual(store.get(DESK), {"color": "#abcdef"})


if __name__ == "__main__":
    unittest.main()
