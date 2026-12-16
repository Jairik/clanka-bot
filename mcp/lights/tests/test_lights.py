"""Protocol, session and MCP-surface tests for the resident lights service.

The protocol vectors are copied from the legacy Go tests so the Python driver
cannot drift from the controllers the old assistant already operated. The BLE
tests use a fake client: no adapter, BlueZ or device is touched.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import types
import unittest
import unittest.mock
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from lights import mcp as mcp_module  # noqa: E402
from lights import protocol  # noqa: E402
from lights.ble import BleSessions, _DirectBleakClient, _reason, bluez_device_path  # noqa: E402
from lights.mcp import LightsMcp  # noqa: E402
from lights.presets import PresetStore  # noqa: E402
from lights.service import Device, LightService, LightsError, parse_devices, reason, select  # noqa: E402


class FakeClient:
    def __init__(self, address: str, timeout: float = 10):
        self.address = address
        self.timeout = timeout
        self.connected = False
        self.connects = 0
        self.disconnects = 0
        self.writes: list[tuple[str, bytes]] = []
        self.fail_next_writes = 0
        self.fail_connect = False
        self.fail_timeouts = 0
        self.write_gate: Optional[asyncio.Event] = None
        self.write_started = asyncio.Event()
        self.disconnect_gate: Optional[asyncio.Event] = None
        self.disconnect_started = asyncio.Event()
        self.connect_delay = 0.0
        self.cleanup_delay = 0.0

    async def connect(self):
        if self.fail_timeouts:
            self.fail_timeouts -= 1
            raise TimeoutError("synthetic backend timeout")
        if self.fail_connect:
            raise OSError("synthetic connect failure")
        try:
            if self.connect_delay:
                await asyncio.sleep(self.connect_delay)
        except asyncio.CancelledError:
            if self.cleanup_delay:
                await asyncio.sleep(self.cleanup_delay)
            raise
        self.connected = True
        self.connects += 1

    async def disconnect(self):
        if self.disconnect_gate is not None:
            gate = self.disconnect_gate
            self.disconnect_gate = None
            self.disconnect_started.set()
            await gate.wait()
        self.connected = False
        self.disconnects += 1

    async def write_gatt_char(self, characteristic, data, response=False):
        if self.write_gate is not None:
            gate = self.write_gate
            self.write_gate = None
            self.write_started.set()
            await gate.wait()
        if self.fail_next_writes:
            self.fail_next_writes -= 1
            self.connected = False
            raise OSError("synthetic lost link")
        if not self.connected:
            raise OSError("synthetic disconnected")
        self.writes.append((characteristic, bytes(data)))

    @property
    def is_connected(self):
        return self.connected


class ClientFactory:
    def __init__(
        self,
        write_gate: Optional[asyncio.Event] = None,
        disconnect_gate: Optional[asyncio.Event] = None,
    ):
        self.clients: list[FakeClient] = []
        self.fail_writes = 0
        self.fail_connects = 0
        self.fail_timeouts = 0
        self.connect_delay = 0.0
        self.cleanup_delay = 0.0
        self.write_gate = write_gate
        self.disconnect_gate = disconnect_gate

    def __call__(self, address, timeout=10):
        client = FakeClient(address, timeout)
        client.fail_next_writes = self.fail_writes
        if self.fail_timeouts:
            self.fail_timeouts -= 1
            client.fail_timeouts = 1
        client.connect_delay = self.connect_delay
        client.cleanup_delay = self.cleanup_delay
        if self.fail_connects:
            self.fail_connects -= 1
            client.fail_connect = True
        client.write_gate = self.write_gate
        client.disconnect_gate = self.disconnect_gate
        self.clients.append(client)
        return client


class ProtocolTests(unittest.TestCase):
    def test_known_bytes(self):
        cases = [
            ("lotus", "power", "on", "7e0004f00001ff00ef"),
            ("lotus", "power", "off", "7e0004000000ff00ef"),
            ("lotus", "color", "#123456", "7e00050312345600ef"),
            ("lotus", "brightness", "50", "7e000132ff00ff00ef"),
            ("lotus", "mode", "rainbow", "7e00038803000000ef"),
            ("lotus", "mode", "pulse", "7e00038b03000000ef"),
            ("bledob", "power", "on", "7e0704ff00010201ef"),
            ("bledob", "power", "off", "7e07040000000201ef"),
            ("bledob", "color", "#ffa94d", "7e070503ffa94d10ef"),
            ("bledob", "brightness", "50", "7e04013201ff0201ef"),
            ("bledob", "mode", "pulse", "7e07038b03ffff00ef"),
            ("lotus", "mode", "strobe", "7e00039603000000ef"),
            ("happy", "power", "on", "cc2333"),
            ("happy", "power", "off", "cc2433"),
            ("happy", "color", "#123456", "5612345600f0aa"),
            ("happy", "brightness", "0", "5600000000f0aa"),
            ("happy", "brightness", "100", "56ffffff00f0aa"),
            ("happy", "mode", "rainbow", "bb251044"),
            ("happy", "mode", "pulse", "bb261044"),
            ("happy", "mode", "strobe", "bb301044"),
        ]
        for device_protocol, operation, value, want in cases:
            with self.subTest(protocol=device_protocol, operation=operation, value=value):
                self.assertEqual(protocol.encode(device_protocol, operation, value).hex(), want)
        for operation in ("power", "brightness", "color", "mode", "unknown"):
            with self.subTest(operation=operation):
                with self.assertRaises(ValueError):
                    protocol.encode("lotus", operation, "invalid")

    def test_happy_brightness_keeps_colour(self):
        cases = [
            ("#ff8000", "50", "5680400000f0aa"),
            ("#ff8000", "0", "5600000000f0aa"),
            ("", "50", "567f7f7f00f0aa"),
            ("#010000", "1", "5601000000f0aa"),
        ]
        for colour, percent, want in cases:
            with self.subTest(colour=colour, percent=percent):
                self.assertEqual(protocol.encode("happy", "brightness", percent, colour).hex(), want)
        self.assertEqual(
            protocol.encode("lotus", "brightness", "50", "#ff8000").hex(),
            "7e000132ff00ff00ef",
        )


class DeviceTests(unittest.TestCase):
    def test_parse_and_select(self):
        devices = parse_devices(
            json.dumps(
                [
                    {"address": "AA:BB:CC:DD:EE:FF", "name": "Desk Lamp", "protocol": "happy"},
                    {"address": "11:22:33:44:55:66", "name": "Shelf", "protocol": "lotus"},
                ]
            )
        )
        self.assertEqual(len(devices), 2)
        self.assertEqual([d.name for d in select("", devices)], ["Desk Lamp", "Shelf"])
        self.assertEqual([d.name for d in select("desk", devices)], ["Desk Lamp"])
        self.assertEqual([d.name for d in select("aa:bb:cc:dd:ee:ff", devices)], ["Desk Lamp"])
        with self.assertRaises(LightsError):
            select("nope", devices)

    def test_accepts_the_legacy_double_encoded_row(self):
        rows = [{"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "lotus"}]
        devices = parse_devices(json.dumps(json.dumps(rows)))
        self.assertEqual([d.name for d in devices], ["Desk"])
        with self.assertRaises(LightsError):
            parse_devices(json.dumps("not a list"))

    def test_rejects_bad_rows(self):
        for raw in (
            "not json",
            "{}",
            json.dumps([{"address": "not-an-address", "name": "x", "protocol": "lotus"}]),
            json.dumps([{"address": "AA:BB:CC:DD:EE:FF", "name": "", "protocol": "lotus"}]),
            json.dumps([{"address": "AA:BB:CC:DD:EE:FF", "name": "x", "protocol": "other"}]),
            json.dumps(
                [
                    {"address": "AA:BB:CC:DD:EE:FF", "name": "a", "protocol": "lotus"},
                    {"address": "aa:bb:cc:dd:ee:ff", "name": "b", "protocol": "lotus"},
                ]
            ),
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(LightsError):
                    parse_devices(raw)


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_operations_share_one_client(self):
        factory = ClientFactory()
        sessions = BleSessions(client_factory=factory)
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"first")
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"second")
        self.assertEqual(len(factory.clients), 1)
        self.assertEqual(factory.clients[0].connects, 1)
        self.assertEqual([data for _, data in factory.clients[0].writes], [b"first", b"second"])

    async def test_reconnects_after_a_lost_link(self):
        factory = ClientFactory()
        sessions = BleSessions(client_factory=factory)
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"first")
        factory.clients[0].connected = False
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"second")
        self.assertEqual(len(factory.clients), 2)
        self.assertEqual(factory.clients[1].writes, [("char", b"second")])
        # The dead client is already disconnected; no close I/O is attempted.
        self.assertFalse(factory.clients[0].connected)

    async def test_failed_write_is_retried_once_on_a_fresh_link(self):
        factory = ClientFactory()
        sessions = BleSessions(client_factory=factory, pace=0)
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"first")
        factory.clients[0].fail_next_writes = 1
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"retry")
        # Every command is an absolute state, so resending is harmless: the
        # dead link is dropped and the write lands on a new connection.
        self.assertEqual(len(factory.clients), 2)
        self.assertEqual([data for _, data in factory.clients[1].writes], [b"retry"])

    async def test_write_failure_on_every_attempt_is_reported(self):
        factory = ClientFactory()
        factory.fail_writes = 3
        sessions = BleSessions(client_factory=factory, pace=0)
        with self.assertRaisesRegex(OSError, "synthetic lost link"):
            await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"x")
        self.assertEqual(len(factory.clients), 3)
        self.assertEqual(sessions.sessions, {})

    async def test_writes_to_one_light_are_paced(self):
        factory = ClientFactory()
        sessions = BleSessions(client_factory=factory, pace=0.1)
        started = time.monotonic()
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"a")
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"b")
        self.assertGreaterEqual(time.monotonic() - started, 0.09)

    async def test_deadline_stops_before_another_attempt(self):
        factory = ClientFactory()
        factory.fail_connects = 3
        sessions = BleSessions(client_factory=factory)
        with self.assertRaises(TimeoutError):
            await sessions.write(
                "AA:BB:CC:DD:EE:FF", "char", b"first", deadline=time.monotonic() - 1
            )
        self.assertEqual(factory.clients, [])

    async def test_connect_timeout_is_capped_by_the_remaining_budget(self):
        factory = ClientFactory()
        sessions = BleSessions(client_factory=factory)
        await sessions.write(
            "AA:BB:CC:DD:EE:FF", "char", b"first", deadline=time.monotonic() + 0.05
        )
        self.assertLessEqual(factory.clients[0].timeout, 0.05)

    async def test_connect_is_cancelled_when_the_budget_expires(self):
        factory = ClientFactory()
        factory.connect_delay = 0.2
        sessions = BleSessions(client_factory=factory)
        with self.assertRaises(TimeoutError):
            await sessions.write(
                "AA:BB:CC:DD:EE:FF", "char", b"first", deadline=time.monotonic() + 0.02
            )
        self.assertEqual(len(factory.clients), 1)
        self.assertFalse(factory.clients[0].connected)

    async def test_backend_timeout_retries_while_budget_remains(self):
        factory = ClientFactory()
        factory.fail_timeouts = 1
        sessions = BleSessions(client_factory=factory)
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"first")
        self.assertEqual(len(factory.clients), 2)
        self.assertEqual(factory.clients[1].writes, [("char", b"first")])

    async def test_timeout_cleanup_does_not_start_another_attempt(self):
        factory = ClientFactory()
        factory.connect_delay = 0.3
        factory.cleanup_delay = 0.2
        sessions = BleSessions(client_factory=factory)
        with self.assertRaises(TimeoutError):
            await sessions.write(
                "AA:BB:CC:DD:EE:FF", "char", b"first", deadline=time.monotonic() + 0.03
            )
        # Bleak's cleanup is awaited before the error is returned, but it must
        # not lead to a retry that could race the cleanup's device disconnect.
        self.assertEqual(len(factory.clients), 1)

    async def test_close_all_waits_for_a_first_connect(self):
        factory = ClientFactory()
        factory.connect_delay = 0.15
        sessions = BleSessions(client_factory=factory)
        write = asyncio.create_task(sessions.write("AA:BB:CC:DD:EE:FF", "char", b"first"))
        await asyncio.sleep(0.02)
        await sessions.close_all()
        await write
        self.assertEqual(sessions.sessions, {})
        self.assertEqual(factory.clients[0].disconnects, 1)

    async def test_a_slow_connect_does_not_block_a_linked_controller(self):
        slow = "AA:BB:CC:DD:EE:FF"
        fast = "BB:CC:DD:EE:FF:AA"

        def factory(address, timeout=10):
            client = FakeClient(address, timeout)
            if address == slow:
                client.connect_delay = 0.3
            return client

        sessions = BleSessions(client_factory=factory, pace=0)
        await sessions.write(fast, "char", b"link")
        first = asyncio.create_task(sessions.write(slow, "char", b"slow"))
        await asyncio.sleep(0.02)
        started = time.monotonic()
        await sessions.write(fast, "char", b"fast")
        self.assertLess(time.monotonic() - started, 0.2)
        await first

    async def test_connects_never_overlap_on_the_adapter(self):
        active = 0
        peak = 0

        class Tracking(FakeClient):
            async def connect(self):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.05)
                active -= 1
                self.connected = True

        sessions = BleSessions(client_factory=lambda a, timeout=10: Tracking(a, timeout))
        await asyncio.gather(
            sessions.write("AA:BB:CC:DD:EE:FF", "char", b"a"),
            sessions.write("BB:CC:DD:EE:FF:AA", "char", b"b"),
        )
        self.assertEqual(peak, 1)

    async def test_command_preempts_a_background_connect(self):
        stuck = "AA:BB:CC:DD:EE:FF"
        healthy = "BB:CC:DD:EE:FF:AA"

        def factory(address, timeout=10):
            client = FakeClient(address, timeout)
            if address == stuck:
                client.connect_delay = 5
            return client

        sessions = BleSessions(client_factory=factory, idle_s=0)
        keepalive = asyncio.create_task(sessions.maintain([stuck], interval=0.01))
        for _ in range(100):
            if sessions._background is not None:
                break
            await asyncio.sleep(0.01)
        started = time.monotonic()
        await sessions.write(healthy, "char", b"now")
        self.assertLess(time.monotonic() - started, 1.0)
        keepalive.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await keepalive

    def test_reason_masks_colon_hyphen_compact_and_dotted_addresses(self):
        text = _reason(
            OSError(
                "failed AA:BB:CC:DD:EE:FF and AA-BB-CC-DD-EE-FF and "
                "AABBCCDDEEFF and AA.BB.CC.DD.EE.FF and AABB.CCDD.EEFF"
            )
        )
        self.assertNotIn("AA:BB", text)
        self.assertNotIn("AA-BB", text)
        self.assertNotIn("AABBCC", text)
        self.assertNotIn("AA.BB", text)
        self.assertNotIn("AABB.", text)
        self.assertEqual(text.count("<addr>"), 5)

    def test_list_reason_masks_addresses(self):
        text = reason(OSError("controller AA:BB:CC:DD:EE:FF did not answer"))
        self.assertNotIn("AA:BB", text)
        self.assertIn("<addr>", text)

    async def test_budget_is_rechecked_after_the_client_factory(self):
        factory = ClientFactory()

        def slow_factory(address, timeout=10):
            time.sleep(0.05)
            return factory(address, timeout)

        sessions = BleSessions(client_factory=slow_factory)
        with self.assertRaises(TimeoutError):
            await sessions.write(
                "AA:BB:CC:DD:EE:FF", "char", b"first", deadline=time.monotonic() + 0.01
            )
        # The factory ran, but the expired budget must stop the connect.
        self.assertEqual(len(factory.clients), 1)
        self.assertEqual(factory.clients[0].connects, 0)

    def test_deeply_nested_legacy_json_is_rejected(self):
        raw = json.dumps("[" * 20000 + "]" * 20000)
        with self.assertRaises(LightsError):
            parse_devices(raw)

    async def test_third_connect_attempt_recovers_a_flaky_controller(self):
        # Pi hardware: about half of the connects drop during service
        # discovery. Two failed connects must not fail the write.
        factory = ClientFactory()
        factory.fail_connects = 2
        sessions = BleSessions(client_factory=factory)
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"first")
        self.assertEqual(len(factory.clients), 3)
        self.assertEqual(factory.clients[2].writes, [("char", b"first")])

    async def test_gives_up_after_three_connect_attempts(self):
        factory = ClientFactory()
        factory.fail_connects = 3
        sessions = BleSessions(client_factory=factory)
        with self.assertRaisesRegex(OSError, "synthetic connect failure"):
            await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"first")
        self.assertEqual(len(factory.clients), 3)
        self.assertEqual(sessions.sessions, {})

    async def test_idle_expiry_closes_the_client(self):
        factory = ClientFactory()
        now = [100.0]
        sessions = BleSessions(client_factory=factory, idle_s=60, clock=lambda: now[0])
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"first")
        now[0] += 61
        await sessions.expire()
        self.assertEqual(factory.clients[0].disconnects, 1)
        self.assertEqual(sessions.sessions, {})

    async def test_cancelled_idle_expiry_keeps_the_client_for_shutdown(self):
        gate = asyncio.Event()
        factory = ClientFactory(disconnect_gate=gate)
        now = [100.0]
        sessions = BleSessions(client_factory=factory, idle_s=60, clock=lambda: now[0])
        await sessions.write("AA:BB:CC:DD:EE:FF", "char", b"first")
        client = factory.clients[0]
        now[0] += 61
        expiry = asyncio.create_task(sessions.expire())
        await asyncio.wait_for(client.disconnect_started.wait(), 1)
        expiry.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await expiry
        # The cancellation must not have removed the still-connected client
        # from the registry before shutdown could disconnect it.
        self.assertIn("AA:BB:CC:DD:EE:FF", sessions.sessions)
        self.assertEqual(client.disconnects, 0)
        await sessions.close_all()
        self.assertEqual(client.disconnects, 1)
        self.assertEqual(sessions.sessions, {})


class KeepaliveTests(unittest.IsolatedAsyncioTestCase):
    async def wait_for(self, predicate, timeout=1.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return False

    def start_keepalive(self, sessions, addresses, **kwargs):
        task = asyncio.create_task(sessions.maintain(addresses, **kwargs))

        async def stop():
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.addAsyncCleanup(stop)
        return task

    async def test_audio_pause_keeps_links_and_allows_on_demand_connect(self):
        async def probe():
            return True

        warm = "AA:BB:CC:DD:EE:FF"
        cold = "BB:CC:DD:EE:FF:AA"
        factory = ClientFactory()
        sessions = BleSessions(client_factory=factory, idle_s=0, is_audio_playing=probe)
        await sessions.write(warm, "char", b"warm")
        first = factory.clients[0]
        self.start_keepalive(sessions, [warm, cold], interval=0.01)
        await asyncio.sleep(0.05)
        # The existing link stays up; no background connect starts during audio.
        self.assertTrue(first.is_connected)
        self.assertEqual(len(factory.clients), 1)
        # A command still connects on demand while audio is playing.
        await sessions.write(cold, "char", b"now")
        self.assertEqual(len(factory.clients), 2)
        self.assertEqual(factory.clients[1].writes, [("char", b"now")])

    async def test_keepalive_resumes_after_audio_stops(self):
        state = {"playing": True}

        async def probe():
            return state["playing"]

        address = "AA:BB:CC:DD:EE:FF"
        factory = ClientFactory()
        sessions = BleSessions(client_factory=factory, idle_s=0, is_audio_playing=probe)
        self.start_keepalive(sessions, [address], interval=0.01)
        await asyncio.sleep(0.05)
        self.assertEqual(factory.clients, [])
        state["playing"] = False
        self.assertTrue(await self.wait_for(lambda: sessions.is_connected(address)))
        self.assertEqual(len(factory.clients), 1)

    async def test_keepalive_fails_open_when_audio_probe_raises(self):
        async def probe():
            raise OSError("no socket")

        address = "AA:BB:CC:DD:EE:FF"
        factory = ClientFactory()
        sessions = BleSessions(client_factory=factory, idle_s=0, is_audio_playing=probe)
        self.assertFalse(await sessions.audio_playing())
        self.start_keepalive(sessions, [address], interval=0.01)
        self.assertTrue(await self.wait_for(lambda: sessions.is_connected(address)))

    async def test_failed_background_connect_backs_off(self):
        address = "AA:BB:CC:DD:EE:FF"
        factory = ClientFactory()
        factory.fail_connects = 100
        sessions = BleSessions(
            client_factory=factory, idle_s=0, backoff_base=0.4, backoff_cap=2.0
        )
        self.start_keepalive(sessions, [address], interval=0.01, timeout=0.5)
        await asyncio.sleep(0.15)
        self.assertEqual(len(factory.clients), 1)
        self.assertEqual(sessions.failures(address), 1)
        self.assertTrue(
            await self.wait_for(lambda: len(factory.clients) >= 2, timeout=1.5)
        )

    async def test_flapping_link_backs_off_instead_of_reconnecting(self):
        address = "AA:BB:CC:DD:EE:FF"
        factory = ClientFactory()
        sessions = BleSessions(client_factory=factory, idle_s=0, backoff_base=0.6)
        self.start_keepalive(sessions, [address], interval=0.01)
        self.assertTrue(await self.wait_for(lambda: sessions.is_connected(address)))
        self.assertEqual(len(factory.clients), 1)
        factory.clients[0].connected = False
        self.assertTrue(await self.wait_for(lambda: not sessions.is_connected(address)))
        await asyncio.sleep(0.15)
        self.assertEqual(len(factory.clients), 1)
        self.assertEqual(sessions.failures(address), 1)

    async def test_stable_link_clears_failure_streak(self):
        now = [100.0]
        address = "AA:BB:CC:DD:EE:FF"
        factory = ClientFactory()
        factory.fail_connects = 1
        sessions = BleSessions(
            client_factory=factory,
            idle_s=0,
            clock=lambda: now[0],
            backoff_base=0.01,
            stable_after=10.0,
        )
        self.start_keepalive(sessions, [address], interval=0.01)
        self.assertTrue(await self.wait_for(lambda: sessions.is_connected(address)))
        self.assertEqual(sessions.failures(address), 1)
        now[0] += 11.0
        self.assertTrue(await self.wait_for(lambda: sessions.failures(address) == 0))

    async def test_flapping_reachable_link_retries_within_flap_cap(self):
        # Dresser connects, drops within seconds, and used to climb to the
        # 5-minute cap; a light that connected recently stops at flap_cap
        # even after several drops in a row.
        address = "AA:BB:CC:DD:EE:FF"
        factory = ClientFactory()
        sessions = BleSessions(
            client_factory=factory,
            idle_s=0,
            backoff_base=5.0,
            flap_cap=0.05,
            clock=lambda: 100.0,
        )
        with unittest.mock.patch("lights.ble.random.uniform", return_value=1.0):
            self.start_keepalive(sessions, [address], interval=0.01)
            for drops in range(1, 6):
                self.assertTrue(await self.wait_for(lambda: sessions.is_connected(address)))
                factory.clients[-1].connected = False
                self.assertTrue(
                    await self.wait_for(lambda: len(factory.clients) == drops + 1, timeout=1.0)
                )
            self.assertGreaterEqual(sessions.failures(address), 5)

    def test_background_delay_caps_recent_and_lapsed_connections(self):
        address = "AA:BB:CC:DD:EE:FF"
        now = [100.0]
        sessions = BleSessions(
            backoff_base=3.0,
            backoff_cap=300.0,
            flap_cap=30.0,
            reachable_window=600.0,
            clock=lambda: now[0],
        )
        sessions._last_connected[address] = 100.0
        with unittest.mock.patch("lights.ble.random.uniform", return_value=1.0):
            for failures, expected in [
                (1, 3.0),
                (2, 6.0),
                (3, 12.0),
                (4, 24.0),
                (5, 30.0),
                (10, 30.0),
                (25, 30.0),
            ]:
                self.assertEqual(sessions._background_delay(failures, address), expected)
            now[0] = 701.0
            self.assertEqual(sessions._background_delay(1, address), 3.0)
            self.assertEqual(sessions._background_delay(5, address), 48.0)
            self.assertEqual(sessions._background_delay(10, address), 300.0)

    async def test_unreachable_light_keeps_the_full_backoff(self):
        address = "AA:BB:CC:DD:EE:FF"
        factory = ClientFactory()
        factory.fail_connects = 100
        sessions = BleSessions(
            client_factory=factory, idle_s=0, backoff_base=5.0, flap_cap=0.05
        )
        with unittest.mock.patch("lights.ble.random.uniform", return_value=1.0):
            self.start_keepalive(sessions, [address], interval=0.01, timeout=0.5)
            self.assertTrue(await self.wait_for(lambda: sessions.failures(address) == 1))
            self.assertAlmostEqual(
                sessions._next_try[address] - time.monotonic(), 5.0, delta=0.2
            )
            self.assertEqual(len(factory.clients), 1)

    async def test_flap_cap_lapses_after_the_reachable_window(self):
        address = "AA:BB:CC:DD:EE:FF"
        now = [100.0]
        factory = ClientFactory()
        sessions = BleSessions(
            client_factory=factory,
            idle_s=0,
            backoff_base=5.0,
            flap_cap=0.05,
            reachable_window=10.0,
            clock=lambda: now[0],
        )
        with unittest.mock.patch("lights.ble.random.uniform", return_value=1.0):
            self.start_keepalive(sessions, [address], interval=0.01)
            self.assertTrue(await self.wait_for(lambda: sessions.is_connected(address)))
            factory.clients[0].connected = False
            self.assertTrue(await self.wait_for(lambda: sessions.failures(address) == 1))
            self.assertAlmostEqual(
                sessions._next_try[address] - time.monotonic(), 0.05, delta=0.05
            )
            # The next connect fails after the reachable window has passed;
            # the backoff climbs to the full 5-minute path again.
            factory.fail_connects = 100
            now[0] += 11.0
            self.assertTrue(
                await self.wait_for(lambda: sessions.failures(address) == 2, timeout=1.0)
            )
            self.assertAlmostEqual(
                sessions._next_try[address] - time.monotonic(), 10.0, delta=0.2
            )

    async def test_long_lived_link_counts_as_reachable_when_it_drops(self):
        address = "AA:BB:CC:DD:EE:FF"
        now = [100.0]
        factory = ClientFactory()
        sessions = BleSessions(
            client_factory=factory,
            idle_s=0,
            backoff_base=100.0,
            backoff_cap=300.0,
            flap_cap=30.0,
            reachable_window=600.0,
            clock=lambda: now[0],
        )
        with unittest.mock.patch("lights.ble.random.uniform", return_value=1.0):
            self.start_keepalive(sessions, [address], interval=0.005)
            self.assertTrue(await self.wait_for(lambda: sessions.is_connected(address)))
            now[0] += 1200.0
            self.assertTrue(
                await self.wait_for(
                    lambda: sessions._last_connected.get(address) == now[0]
                )
            )
            factory.clients[0].connected = False
            self.assertTrue(await self.wait_for(lambda: sessions.failures(address) == 1))
            self.assertAlmostEqual(
                sessions._next_try[address] - time.monotonic(), 30.0, delta=0.2
            )
            self.assertEqual(sessions._background_delay(10, address), 30.0)


class DirectBleakClientTests(unittest.IsolatedAsyncioTestCase):
    def fake_bleak(self, known_paths, scan_device=True):
        made = []
        scans = []

        class FakeBLEDevice:
            def __init__(self, address, name, details, **kwargs):
                self.address = address
                self.name = name
                self.details = details

        class FakeClient:
            def __init__(self, device, timeout=10):
                self.device = device
                self.timeout = timeout
                self.connected = False
                self.writes = []
                self.services = "services"
                made.append(self)

            async def connect(self):
                self.connected = True

            async def disconnect(self):
                self.connected = False

            @property
            def is_connected(self):
                return self.connected

            async def write_gatt_char(self, characteristic, data, response=False):
                self.writes.append((characteristic, data, response))

        class FakeScanner:
            @classmethod
            async def find_device_by_address(cls, address, timeout=10, **kwargs):
                scans.append((address, timeout))
                if not scan_device:
                    return None
                path = bluez_device_path("/org/bluez/hci0", address)
                return FakeBLEDevice(address, "Fallback", {"path": path})

        class FakeNotFoundError(Exception):
            def __init__(self, identifier, *args):
                super().__init__(*args)
                self.identifier = identifier

        class FakeManager:
            def get_default_adapter(self):
                return "/org/bluez/hci0"

            def get_device_address(self, path):
                if path not in known_paths:
                    raise RuntimeError("device not found")
                return known_paths[path]

        async def get_manager():
            return FakeManager()

        modules = {}
        bleak = types.ModuleType("bleak")
        bleak.BleakClient = FakeClient
        bleak.BleakScanner = FakeScanner
        backends = types.ModuleType("bleak.backends")
        backends.__path__ = []
        bleak.backends = backends
        bluez = types.ModuleType("bleak.backends.bluezdbus")
        bluez.__path__ = []
        backends.bluezdbus = bluez
        manager = types.ModuleType("bleak.backends.bluezdbus.manager")
        manager.get_global_bluez_manager = get_manager
        bluez.manager = manager
        device = types.ModuleType("bleak.backends.device")
        device.BLEDevice = FakeBLEDevice
        backends.device = device
        exc = types.ModuleType("bleak.exc")
        exc.BleakDeviceNotFoundError = FakeNotFoundError
        bleak.exc = exc
        modules.update(
            {
                "bleak": bleak,
                "bleak.backends": backends,
                "bleak.backends.bluezdbus": bluez,
                "bleak.backends.bluezdbus.manager": manager,
                "bleak.backends.device": device,
                "bleak.exc": exc,
            }
        )
        return modules, made, scans, FakeNotFoundError

    async def test_known_device_connects_without_scanning(self):
        address = "AA:BB:CC:DD:EE:FF"
        path = bluez_device_path("/org/bluez/hci0", address)
        modules, made, scans, _ = self.fake_bleak({path: address})
        with unittest.mock.patch.dict(sys.modules, modules):
            client = _DirectBleakClient(address, 4.0)
            await client.connect()
            self.assertEqual(scans, [])
            self.assertEqual(len(made), 1)
            self.assertEqual(made[0].device.details["path"], path)
            self.assertEqual(made[0].timeout, 4.0)
            self.assertTrue(client.is_connected)
            self.assertEqual(client.services, "services")
            await client.write_gatt_char("char", b"x", response=True)
            self.assertEqual(made[0].writes, [("char", b"x", True)])
            await client.disconnect()
            self.assertFalse(client.is_connected)
            self.assertFalse(made[0].connected)

    async def test_unknown_device_scans_once_as_fallback(self):
        address = "AA:BB:CC:DD:EE:FF"
        modules, made, scans, _ = self.fake_bleak({})
        with unittest.mock.patch.dict(sys.modules, modules):
            client = _DirectBleakClient(address, 4.0)
            await client.connect()
            self.assertEqual(scans, [(address, 4.0)])
            self.assertEqual(
                made[0].device.details["path"], bluez_device_path("/org/bluez/hci0", address)
            )
            self.assertTrue(client.is_connected)

    async def test_missing_device_raises_bleak_not_found(self):
        address = "AA:BB:CC:DD:EE:FF"
        modules, _, _, not_found = self.fake_bleak({}, scan_device=False)
        with unittest.mock.patch.dict(sys.modules, modules):
            client = _DirectBleakClient(address, 4.0)
            with self.assertRaises(not_found):
                await client.connect()
            self.assertFalse(client.is_connected)


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_and_partial_failure(self):
        factory = ClientFactory()
        service = LightService(
            parse_devices(
                json.dumps(
                    [
                        {"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "happy"},
                        {"address": "11:22:33:44:55:66", "name": "Shelf", "protocol": "lotus"},
                    ]
                )
            ),
            BleSessions(client_factory=factory),
        )
        self.assertEqual(await service.apply("", "power", "on"), "Light command sent.")
        # A happy colour is remembered in-process for the later brightness write.
        await service.apply("Desk", "color", "#ff8000")
        await service.apply("Desk", "brightness", "50")
        self.assertEqual(factory.clients[0].writes[-1][1].hex(), "5680400000f0aa")
        # Shelf's link is gone for both attempts; Desk still answers.
        factory.clients[1].fail_next_writes = 2
        factory.fail_writes = 2
        result = await service.apply("", "power", "off")
        self.assertEqual(result, "Done for 1 of 2 lights. Retrying Shelf in the background.")
        self.assertIn("Shelf:", service.describe())

    async def test_timeout_replaces_the_last_success_in_the_list(self):
        gate = asyncio.Event()
        factory = ClientFactory()
        service = LightService(
            parse_devices(
                json.dumps([{"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "lotus"}])
            ),
            BleSessions(client_factory=factory),
        )
        await service.apply("Desk", "power", "on")
        self.assertIn("Last command sent", service.describe())
        factory.clients[0].write_gate = gate
        with (
            unittest.mock.patch("lights.service.WRITE_BUDGET", 0.05),
            self.assertRaisesRegex(LightsError, "no answer within"),
        ):
            await service.apply("Desk", "power", "off")
        self.assertIn("0 of 1 answered; Desk: no answer within", service.describe())
        gate.set()

    async def test_unknown_and_disabled(self):
        service = LightService([], BleSessions(client_factory=ClientFactory()))
        with self.assertRaises(LightsError):
            await service.apply("", "power", "on")
        self.assertIn("No lights configured", service.describe())

    async def test_concurrent_color_and_brightness_keep_the_new_color(self):
        gate = asyncio.Event()
        factory = ClientFactory(write_gate=gate)
        service = LightService(
            parse_devices(
                json.dumps([{"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "happy"}])
            ),
            BleSessions(client_factory=factory),
        )
        colour = asyncio.create_task(service.apply("Desk", "color", "#ff0000"))
        for _ in range(100):
            if factory.clients:
                break
            await asyncio.sleep(0.01)
        self.assertTrue(factory.clients)
        client = factory.clients[0]
        await asyncio.wait_for(client.write_started.wait(), 1)
        # The colour write is inside BLE. Brightness starts now; it must wait
        # for the colour cache update instead of encoding against no colour.
        brightness = asyncio.create_task(service.apply("Desk", "brightness", "50"))
        await asyncio.sleep(0.05)
        self.assertEqual(client.writes, [])
        gate.set()
        self.assertEqual(await colour, "Light command sent.")
        self.assertEqual(await brightness, "Light command sent.")
        self.assertEqual(
            [data.hex() for _, data in client.writes],
            ["cc2333", "56ff000000f0aa", "5680000000f0aa"],
        )

    async def test_color_and_mode_switch_the_light_on_first(self):
        factory = ClientFactory()
        service = LightService(
            parse_devices(
                json.dumps([{"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "happy"}])
            ),
            BleSessions(client_factory=factory),
        )
        await service.apply("Desk", "color", "#ff0000")
        await service.apply("Desk", "brightness", "50")
        await service.apply("Desk", "mode", "pulse")
        power_on = protocol.encode("happy", "power", "on", "")
        writes = [data for c in factory.clients for _, data in c.writes]
        self.assertEqual(writes[0], power_on)
        self.assertEqual(writes[1], protocol.encode("happy", "color", "#ff0000", ""))
        # Brightness is not preceded by a power-on; the mode is.
        self.assertEqual(writes[3], power_on)
        self.assertEqual(len(writes), 5)


class McpSurfaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        factory = ClientFactory()
        self.service = LightService(
            parse_devices(
                json.dumps([{"address": "AA:BB:CC:DD:EE:FF", "name": "Desk", "protocol": "lotus"}])
            ),
            BleSessions(client_factory=factory),
        )
        self.token = "lights-fixture-token-0123456789"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = PresetStore(Path(self.tmp.name) / "presets.json")
        self.mcp = LightsMcp(self.service, self.token, self.store)
        self.server = await asyncio.start_server(
            lambda r, w: mcp_module.handle(r, w, self.mcp, self.token), "127.0.0.1", 0
        )
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()

    async def request(self, method, path, payload=None, token=None):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        body = b"" if payload is None else json.dumps(payload).encode()
        headers = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1", "Connection: close"]
        if token is not None:
            headers.append(f"Authorization: Bearer {token}")
        if payload is not None:
            headers.append("Content-Type: application/json")
            headers.append(f"Content-Length: {len(body)}")
        writer.write(("\r\n".join(headers) + "\r\n\r\n").encode() + body)
        await writer.drain()
        raw = await reader.read()
        writer.close()
        head, _, rest = raw.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        return status, rest

    async def test_health_needs_no_token(self):
        status, body = await self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["enabled"])

    async def test_mcp_requires_bearer(self):
        for token in (None, "", "wrong-token"):
            with self.subTest(token=token):
                status, _ = await self.request("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token)
                self.assertEqual(status, 401)

    async def test_tools_are_scoped(self):
        status, body = await self.request(
            "POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.token
        )
        self.assertEqual(status, 200)
        tools = {tool["name"] for tool in json.loads(body)["result"]["tools"]}
        self.assertEqual(
            tools, {"lights_list", "lights_set", "lights_presets", "lights_apply_preset"}
        )
        self.assertNotIn("scan", tools)

    async def test_initialize_and_call(self):
        status, body = await self.request(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            self.token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["result"]["serverInfo"]["name"], "clanka-lights")
        status, body = await self.request(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "lights_set", "arguments": {"operation": "power", "value": "on"}},
            },
            self.token,
        )
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["result"]["isError"])
        self.assertIn("Light command sent", json.loads(body)["result"]["content"][0]["text"])
        status, body = await self.request(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "lights_set", "arguments": {"operation": "power", "value": "invalid"}},
            },
            self.token,
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["result"]["isError"])

    async def test_presets_can_be_listed_and_applied(self):
        self.store.save([{"name": "Night", "lights": {"Desk": {"power": "off"}}}])
        status, body = await self.request(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "lights_presets"}},
            self.token,
        )
        self.assertEqual(status, 200)
        result = json.loads(body)["result"]
        self.assertFalse(result["isError"])
        presets = json.loads(result["content"][0]["text"])["presets"]
        self.assertEqual([p["name"] for p in presets], ["Night"])
        self.assertEqual(presets[0]["lights"]["Desk"], {"power": "off"})

        status, body = await self.request(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "lights_apply_preset", "arguments": {"name": "Night"}},
            },
            self.token,
        )
        self.assertEqual(status, 200)
        result = json.loads(body)["result"]
        self.assertFalse(result["isError"])
        self.assertIn("Preset Night sent", result["content"][0]["text"])

        status, body = await self.request(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "lights_apply_preset", "arguments": {"name": "Nope"}},
            },
            self.token,
        )
        result = json.loads(body)["result"]
        self.assertTrue(result["isError"])
        self.assertIn("unknown preset", result["content"][0]["text"])

    async def test_presets_disabled_without_state_dir(self):
        disconnected = LightsMcp(self.service, self.token)
        result = await disconnected.call_tool({"name": "lights_presets"})
        self.assertTrue(result["isError"])
        self.assertIn("LIGHTS_STATE_DIR", result["content"][0]["text"])

    async def test_notification_is_accepted_without_a_body(self):
        status, body = await self.request(
            "POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, self.token
        )
        self.assertEqual(status, 202)
        self.assertEqual(body, b"")

    async def test_rejects_a_non_2_0_jsonrpc_version(self):
        for payload in (
            {"jsonrpc": "1.0", "id": 1, "method": "ping"},
            {"jsonrpc": 2.0, "id": 2, "method": "ping"},
            {"id": 3, "method": "ping"},
        ):
            with self.subTest(payload=payload):
                status, body = await self.request("POST", "/mcp", payload, self.token)
                self.assertEqual(status, 200)
                error = json.loads(body)["error"]
                self.assertEqual(error["code"], -32600)
                self.assertEqual(error["message"], "Invalid Request")


if __name__ == "__main__":
    unittest.main()
