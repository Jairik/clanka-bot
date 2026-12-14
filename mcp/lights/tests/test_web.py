"""Browser page and JSON API tests for the lights web listener."""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from lights.ble import BleSessions  # noqa: E402
from lights.service import LightService, parse_devices  # noqa: E402
from lights.web import handle_web  # noqa: E402
from test_lights import ClientFactory  # noqa: E402

DEVICES = json.dumps(
    [
        {"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "lotus"},
        {"address": "11:22:33:44:55:66", "name": "Shelf", "protocol": "happy"},
    ]
)


class WebTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, service):
        self.server = await asyncio.start_server(lambda r, w: handle_web(r, w, service), "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncSetUp(self):
        self.factory = ClientFactory()
        self.service = LightService(parse_devices(DEVICES), BleSessions(client_factory=self.factory))
        await self.start(self.service)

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
        self.assertIn(b"<title>Lights</title>", body)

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

    async def test_disabled_service(self):
        await self.asyncTearDown()
        await self.start(None)
        status, _, _ = await self.request("GET", "/api/lights")
        self.assertEqual(status, 503)
        status, _, _ = await self.request("GET", "/")
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
