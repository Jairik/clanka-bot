"""Browser page and JSON API tests for the lights web listener."""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
import time
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import tempfile  # noqa: E402

from lights import service as service_module  # noqa: E402
from lights.ble import BleSessions  # noqa: E402
from lights.presets import PresetStore  # noqa: E402
from lights.service import LightService, parse_devices  # noqa: E402
from lights.web import handle_web  # noqa: E402
from test_lights import ClientFactory, FakeClient  # noqa: E402

DEVICES = json.dumps(
    [
        {"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "lotus"},
        {"address": "11:22:33:44:55:66", "name": "Shelf", "protocol": "happy"},
    ]
)


class WebTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, service, store=None):
        self.server = await asyncio.start_server(lambda r, w: handle_web(r, w, service, store), "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncSetUp(self):
        self.factory = ClientFactory()
        self.service = LightService(parse_devices(DEVICES), BleSessions(client_factory=self.factory))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = PresetStore(Path(self.tmp.name) / "presets.json")
        await self.start(self.service, self.store)

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()

    async def request(self, method, path, body=b"", content_type="application/json"):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        headers = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1", "Connection: close"]
        if body:
            headers += [f"Content-Type: {content_type}", f"Content-Length: {len(body)}"]
        writer.write(("\r\n".join(headers) + "\r\n\r\n").encode() + body)
        await writer.drain()
        raw = await reader.read()
        writer.close()
        head, _, rest = raw.partition(b"\r\n\r\n")
        return int(head.split(b" ", 2)[1]), head, rest

    async def test_page_is_served(self):
        status, head, body = await self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"text/html", head)
        self.assertIn(b"<title>lights n' shii</title>", body)
        self.assertIn(b"/manifest.webmanifest", body)
        self.assertNotIn(b"Cache-Control", head)

    async def test_home_screen_assets(self):
        status, head, body = await self.request("GET", "/manifest.webmanifest")
        self.assertEqual(status, 200)
        self.assertIn(b"Content-Type: application/manifest+json", head)
        self.assertIn(b"max-age=86400", head)
        manifest = json.loads(body)
        self.assertEqual(manifest["display"], "standalone")
        self.assertTrue(any("maskable" in icon.get("purpose", "") for icon in manifest["icons"]))
        for size in (180, 192, 512):
            with self.subTest(size=size):
                status, head, body = await self.request("GET", f"/static/icon-{size}.png")
                self.assertEqual(status, 200)
                self.assertIn(b"Content-Type: image/png", head)
                self.assertIn(b"max-age=86400", head)
                self.assertTrue(body.startswith(b"\x89PNG"))
                self.assertEqual(body[16:24], size.to_bytes(4, "big") * 2)
        status, head, body = await self.request("GET", "/static/icon.svg")
        self.assertEqual(status, 200)
        self.assertIn(b"Content-Type: image/svg+xml", head)
        self.assertIn(b"<svg", body)

    async def test_unknown_static_files_are_private(self):
        for path in ("/static/missing.png", "/static/../web.py"):
            status, _, _ = await self.request("GET", path)
            self.assertEqual(status, 404)

    async def test_list_hides_addresses(self):
        status, _, body = await self.request("GET", "/api/lights")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual([l["name"] for l in data["lights"]], ["Desk", "Shelf"])
        self.assertNotIn(b"AA:BB", body)

    async def test_set_writes_to_device(self):
        payload = json.dumps({"device": "Desk", "operation": "power", "value": "on"}).encode()
        status, _, body = await self.request("POST", "/api/set", payload)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertEqual([c.address for c in self.factory.clients], ["AA:BB:CC:DD:EE:FF"])
        self.assertEqual(len(self.factory.clients[0].writes), 1)

    async def test_set_reports_invalid_value(self):
        payload = json.dumps({"device": "Desk", "operation": "brightness", "value": "200"}).encode()
        status, _, body = await self.request("POST", "/api/set", payload)
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["ok"])

    async def test_set_requires_json_content_type(self):
        # A cross-site form post cannot use application/json without a CORS
        # preflight, which this server never grants.
        payload = b"device=Desk&operation=power&value=on"
        status, head, _ = await self.request("POST", "/api/set", payload, "application/x-www-form-urlencoded")
        self.assertEqual(status, 415)
        self.assertNotIn(b"Access-Control", head)
        self.assertEqual(self.factory.clients, [])

    async def test_get_on_set_is_refused(self):
        status, _, _ = await self.request("GET", "/api/set")
        self.assertEqual(status, 405)

    async def post(self, path, payload):
        status, _, body = await self.request("POST", path, json.dumps(payload).encode())
        return status, json.loads(body)

    def writes(self, address):
        return [w for c in self.factory.clients if c.address == address for w in c.writes]

    async def test_set_selected_devices(self):
        status, data = await self.post("/api/set", {"devices": ["Shelf"], "operation": "power", "value": "off"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual({c.address for c in self.factory.clients}, {"11:22:33:44:55:66"})

    async def test_set_rejects_bad_device_list(self):
        status, _ = await self.post("/api/set", {"devices": "Shelf", "operation": "power", "value": "off"})
        self.assertEqual(status, 400)

    async def test_preset_round_trip_and_apply(self):
        presets = [
            {"name": "Night", "lights": {"Desk": {"color": "#FFA94D", "brightness": 30}, "Shelf": {"power": "off"}}}
        ]
        status, data = await self.post("/api/presets", presets)
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["presets"][0]["lights"]["Desk"]["color"], "#ffa94d")
        _, _, body = await self.request("GET", "/api/lights")
        self.assertEqual(json.loads(body)["presets"][0]["name"], "Night")
        status, data = await self.post("/api/preset", {"name": "Night"})
        self.assertTrue(data["ok"], data)
        # Desk: power on, colour, brightness. Shelf: power off.
        self.assertEqual(len(self.writes("AA:BB:CC:DD:EE:FF")), 3)
        self.assertEqual(len(self.writes("11:22:33:44:55:66")), 1)

    async def test_lights_report_link_state(self):
        _, _, body = await self.request("GET", "/api/lights")
        self.assertEqual([l["link"] for l in json.loads(body)["lights"]], ["offline", "offline"])
        await self.post("/api/set", {"device": "Desk", "operation": "power", "value": "on"})
        _, _, body = await self.request("GET", "/api/lights")
        self.assertEqual([l["link"] for l in json.loads(body)["lights"]], ["ok", "offline"])

    async def test_preset_names_lights_being_retried(self):
        self.factory.fail_connects = 99
        presets = [{"name": "Night", "lights": {"Desk": {"power": "off"}, "Shelf": {"power": "off"}}}]
        await self.post("/api/presets", presets)
        with unittest.mock.patch.object(service_module, "WRITE_BUDGET", 0.3):
            _, data = await self.post("/api/preset", {"name": "Night"})
        self.assertFalse(data["ok"])
        self.assertEqual(data["text"], "Preset Night: 0 of 2 lights. Retrying Desk, Shelf.")
        _, _, body = await self.request("GET", "/api/lights")
        self.assertEqual({l["link"] for l in json.loads(body)["lights"]}, {"retrying"})

    async def test_preset_validation(self):
        for bad in (
            [{"name": "", "lights": {"Desk": {"power": "off"}}}],
            [{"name": "X", "lights": {}}],
            [{"name": "X", "lights": {"Desk": {"color": "red"}}}],
            [{"name": "X", "lights": {"Desk": {"mode": "disco"}}}],
            [{"name": "X", "lights": {"Desk": {"power": "off"}}}, {"name": "x", "lights": {"Desk": {"power": "off"}}}],
        ):
            with self.subTest(bad=bad):
                _, data = await self.post("/api/presets", bad)
                self.assertFalse(data["ok"])
        self.assertFalse(self.store.path.exists())

    async def test_unknown_preset(self):
        _, data = await self.post("/api/preset", {"name": "Nope"})
        self.assertFalse(data["ok"])

    async def test_disabled_service(self):
        await self.asyncTearDown()
        await self.start(None)
        status, _, _ = await self.request("GET", "/api/lights")
        self.assertEqual(status, 503)
        status, _, _ = await self.request("GET", "/")
        self.assertEqual(status, 200)


class SlowFirstLight(ClientFactory):
    """The first light never finishes connecting; the second is healthy."""

    def __call__(self, address, timeout=10):
        client = super().__call__(address, timeout)
        if address == "AA:BB:CC:DD:EE:FF":
            client.connect_delay = 60
        return client


class GroupTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_light_does_not_starve_the_next(self):
        factory = SlowFirstLight()
        sessions = BleSessions(client_factory=factory)
        # The slow light has a failure streak, as the keepalive would record.
        sessions._failures["AA:BB:CC:DD:EE:FF"] = 3
        service = LightService(parse_devices(DEVICES), sessions)
        with unittest.mock.patch.object(service_module, "WRITE_BUDGET", 0.3):
            text = await service.apply("all", "power", "on")
        self.assertEqual(text, "Done for 1 of 2 lights. Retrying Desk in the background.")
        shelf = [c for c in factory.clients if c.address == "11:22:33:44:55:66"]
        self.assertEqual(len(shelf[0].writes), 1)
        self.assertIn("Desk", service.status)

    async def test_keepalive_connects_and_write_reuses_it(self):
        factory = ClientFactory()
        sessions = BleSessions(client_factory=factory, idle_s=0)
        task = asyncio.create_task(sessions.maintain(["AA:BB:CC:DD:EE:FF"], interval=0.01))
        for _ in range(100):
            if sessions.sessions:
                break
            await asyncio.sleep(0.01)
        await sessions.expire()
        self.assertIn("AA:BB:CC:DD:EE:FF", sessions.sessions)
        await sessions.write("AA:BB:CC:DD:EE:FF", "fff3", b"x")
        self.assertEqual(len(factory.clients), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task


class RetryTests(unittest.IsolatedAsyncioTestCase):
    def make(self, fail_connects, ttl=600.0):
        self.factory = ClientFactory()
        self.factory.fail_connects = fail_connects
        devices = parse_devices(json.dumps([{"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "lotus"}]))
        return LightService(devices, BleSessions(client_factory=self.factory, pace=0), retry_ttl=ttl)

    def test_schedule_backs_off_in_five_second_steps_to_a_minute(self):
        self.assertEqual(
            [service_module.retry_delay(n) for n in range(0, 14)],
            [3, 8, 13, 18, 23, 28, 33, 38, 43, 48, 53, 58, 60, 60],
        )

    async def test_failed_command_is_delivered_by_a_retry(self):
        service = self.make(fail_connects=3)
        with self.assertRaisesRegex(service_module.LightsError, "retrying"):
            await service.apply("Desk", "color", "#ff0000")
        self.assertEqual(service.pending_names(), ["Desk"])
        with unittest.mock.patch.object(service_module, "RETRY_FIRST", 0.05):
            service._pending["AA:BB:CC:DD:EE:FF"].next_try = 0
            task = asyncio.create_task(service.run_retries(tick=0.01))
            for _ in range(200):
                if not service.pending_names():
                    break
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(service.pending_names(), [])
        sent = [data for c in self.factory.clients for _, data in c.writes]
        self.assertEqual(sent, [bytes.fromhex("7e0004f00001ff00ef"), bytes.fromhex("7e000503ff000000ef")])
        self.assertIn("delivered", service.status)

    async def test_failed_retry_moves_down_the_schedule(self):
        service = self.make(fail_connects=6)
        with self.assertRaises(service_module.LightsError):
            await service.apply("Desk", "power", "on")
        pending = service._pending["AA:BB:CC:DD:EE:FF"]
        await service._deliver(service.devices[0])
        self.assertEqual(pending.attempts, 1)
        self.assertGreater(pending.next_try - time.monotonic(), 7)

    async def test_queue_expires_after_ttl(self):
        service = self.make(fail_connects=3, ttl=0.01)
        with self.assertRaises(service_module.LightsError):
            await service.apply("Desk", "power", "on")
        await asyncio.sleep(0.02)
        task = asyncio.create_task(service.run_retries(tick=0.01))
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(service.pending_names(), [])
        self.assertIn("gave up", service.status)
        self.assertEqual(len(self.factory.clients), 3)

    def test_merge_keeps_only_the_latest_wanted_state(self):
        ops = {}
        service_module.merge_op(ops, "color", "#ff0000")
        service_module.merge_op(ops, "brightness", "40")
        service_module.merge_op(ops, "color", "#00ff00")
        self.assertEqual(list(ops.items()), [("brightness", "40"), ("color", "#00ff00")])
        service_module.merge_op(ops, "mode", "pulse")
        self.assertEqual(ops, {"mode": "pulse"})
        service_module.merge_op(ops, "power", "off")
        self.assertEqual(ops, {"power": "off"})

    async def test_later_success_settles_the_queue(self):
        service = self.make(fail_connects=3)
        with self.assertRaises(service_module.LightsError):
            await service.apply("Desk", "color", "#ff0000")
        await service.apply("Desk", "color", "#00ff00")
        self.assertEqual(service.pending_names(), [])

    async def test_audio_playing_holds_background_retries(self):
        state = {"playing": True}

        async def probe():
            return state["playing"]

        factory = ClientFactory()
        factory.fail_connects = 3
        devices = parse_devices(
            json.dumps([{"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "lotus"}])
        )
        sessions = BleSessions(
            client_factory=factory, pace=0, is_audio_playing=probe
        )
        service = LightService(devices, sessions, retry_ttl=600.0)
        with self.assertRaises(service_module.LightsError):
            await service.apply("Desk", "power", "on")
        service._pending["AA:BB:CC:DD:EE:FF"].next_try = 0
        task = asyncio.create_task(service.run_retries(tick=0.01))
        await asyncio.sleep(0.05)
        self.assertEqual(service.pending_names(), ["Desk"])
        self.assertEqual(len(factory.clients), 3)
        state["playing"] = False
        for _ in range(200):
            if not service.pending_names():
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(service.pending_names(), [])
        self.assertGreaterEqual(len(factory.clients), 4)


if __name__ == "__main__":
    unittest.main()
