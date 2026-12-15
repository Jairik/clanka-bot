"""Effects HTTP API, sunrise ramp, baseline restore and prepare-hold tests."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from lights import mcp as mcp_module  # noqa: E402
from lights import protocol  # noqa: E402
from lights.ble import BleSessions  # noqa: E402
from lights.effects import BaselineStore, EffectEngine, sunrise_color  # noqa: E402
from lights.mcp import LightsMcp  # noqa: E402
from lights.presets import PresetStore  # noqa: E402
from lights.service import LightService, parse_devices  # noqa: E402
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

    def test_baseline_store_is_in_memory_without_state_dir(self):
        store = BaselineStore(None)
        devices = parse_devices(DEVICES)
        store.record([devices[0]], "color", "#ABCDEF")
        self.assertTrue(store)
        self.assertEqual(store.get(DESK), {"color": "#abcdef"})


if __name__ == "__main__":
    unittest.main()
