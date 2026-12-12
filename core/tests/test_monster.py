"""Monster plugin tests: auth chain, caching, 401 retry, backoff, datapoints, scenes.

Every HTTP call goes to a fake RFC 7230 server on 127.0.0.1 built from stdlib
``http.server``; no external host, account or credential is involved. The
suite runs under plain ``unittest`` like the rest of ``core/tests``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

CORE = Path(__file__).resolve().parents[1]
PLUGIN = CORE / "plugins" / "monster"
PACKAGE = "monster_plugin"


def _load_plugin() -> None:
    if PACKAGE in sys.modules:
        return
    spec = importlib.util.spec_from_file_location(
        PACKAGE, PLUGIN / "__init__.py", submodule_search_locations=[str(PLUGIN)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = module
    spec.loader.exec_module(module)


_load_plugin()

from monster_plugin import monster_client as client_mod
from monster_plugin import monster_service as service_mod
from monster_plugin import monster_tools as tools_mod

PARTNER_ID = client_mod.PARTNER_ID
DEVICES_PATH = "/apiv1/devices.json"
TOKEN_PATH = "/api/v1/token_sign_in"
TICKET_PATH = f"/v2/partner/{PARTNER_ID}/acquire_ticket"
LOGIN_PATH = "/v4/auth/login"

DEVICE_ONE = {"dsn": "DSN1", "product_name": "Desk Bar", "oem_model": "MNW7-2027-ICW"}
DEVICE_TWO = {"dsn": "DSN2", "product_name": "Desk Strip", "oem_model": "STRIP-1"}

PROPS_WHITE = {
    "power": 1,
    "mode": "white",
    "brightness": 72,
    "color_bright": 40,
    "color_select": 0x336699,
    "color_temp": 50,
    "st00": json.dumps({"n": "Reading"}),
    "st16": json.dumps({"n": "Too High"}),
    "dyn03": json.dumps({"n": "Sunset"}),
    "diy01": json.dumps({"n": "My Glow"}),
    "st01": "not-json",
}

PROPS_COLOR = {"power": 0, "mode": "color", "brightness": 90, "color_bright": 20}


def devices_payload(*devices: dict[str, str]) -> list[dict[str, Any]]:
    return [{"device": device} for device in devices]


def props_payload(props: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"property": {"name": name, "value": value}} for name, value in props.items()]


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeCloud:
    """A tiny replay router: each (method, path) answers queued or fixed replies."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.routes: dict[tuple[str, str], list[tuple[int, Any]]] = {}

    def add(self, method: str, path: str, status: int = 200, payload: Any = None) -> None:
        self.routes.setdefault((method, path), []).append((status, payload))

    def replace(self, method: str, path: str, status: int = 200, payload: Any = None) -> None:
        self.routes[(method, path)] = [(status, payload)]

    def respond(self, method: str, path: str, headers: dict[str, str], body: Any):
        self.requests.append(
            {"method": method, "path": path, "headers": headers, "body": body}
        )
        queue = self.routes.get((method, path))
        if queue:
            if len(queue) > 1:
                return queue.pop(0)
            return queue[0]
        if method == "POST" and path.endswith("/datapoints.json"):
            return 200, None
        return 404, None

    def count(self, method: str | None = None, path: str | None = None) -> int:
        return sum(
            1
            for request in self.requests
            if (method is None or request["method"] == method)
            and (path is None or request["path"] == path)
        )

    def bodies(self, path: str) -> list[Any]:
        return [request["body"] for request in self.requests if request["path"] == path]


def start_server(fake: FakeCloud) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _do(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = None
            status, payload = fake.respond(self.command, self.path, dict(self.headers), body)
            data = b"" if payload is None else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            if data:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data:
                self.wfile.write(data)

        do_GET = _do
        do_POST = _do
        do_PUT = _do

        def log_message(self, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    return server


class MonsterTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeCloud()
        self.server = start_server(self.fake)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        host, port = self.server.server_address
        base = f"http://{host}:{port}"
        self.urls = client_mod.MonsterURLs(base, base, base, base)
        self.clock = Clock()
        self.proxy = mock.patch.dict(
            os.environ, {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
        )
        self.proxy.start()
        self.addCleanup(self.proxy.stop)

    def add_auth(self, tokens: tuple[str, str] = ("ayla-1", "ayla-1")) -> None:
        first, second = tokens
        self.fake.add("POST", LOGIN_PATH, 200, {"accessToken": "copilot-" + first})
        self.fake.add("POST", TICKET_PATH, 200, {"partnerTicket": "ticket-" + first})
        self.fake.add(
            "POST", TOKEN_PATH, 200, {"access_token": first, "expires_in": 3600}
        )
        if second != first:
            self.fake.add(
                "POST", TOKEN_PATH, 200, {"access_token": second, "expires_in": 3600}
            )

    def client(self) -> client_mod.MonsterClient:
        return client_mod.MonsterClient(self.urls, now=self.clock, timeout=5.0)

    def service(
        self,
        client: client_mod.MonsterClient | None = None,
        credentials=("owner@example.test", "s3cret"),
    ) -> service_mod.MonsterService:
        return service_mod.MonsterService(
            client or self.client(),
            (lambda: credentials) if credentials is not None else (lambda: None),
            now=self.clock,
        )

    def add_default_account(self) -> None:
        self.fake.add("GET", DEVICES_PATH, 200, devices_payload(DEVICE_ONE, DEVICE_TWO))
        self.fake.add(
            "GET", "/apiv1/dsns/DSN1/properties.json", 200, props_payload(PROPS_WHITE)
        )
        self.fake.add(
            "GET", "/apiv1/dsns/DSN2/properties.json", 200, props_payload(PROPS_COLOR)
        )

    def datapoints(self) -> list[tuple[str, Any]]:
        out = []
        for request in self.fake.requests:
            if request["method"] == "POST" and request["path"].endswith("/datapoints.json"):
                out.append((request["path"], request["body"]["datapoint"]["value"]))
        return out


class AuthChainTests(MonsterTestBase):
    def test_sign_in_chain_sends_the_documented_bodies_and_headers(self) -> None:
        self.add_auth()
        self.fake.add("GET", DEVICES_PATH, 200, devices_payload(DEVICE_ONE))
        client = self.client()

        devices = client.devices("owner@example.test", "s3cret")

        self.assertEqual([device.dsn for device in devices], ["DSN1"])
        self.assertEqual(
            [(request["method"], request["path"]) for request in self.fake.requests],
            [
                ("POST", LOGIN_PATH),
                ("POST", TICKET_PATH),
                ("POST", TOKEN_PATH),
                ("GET", DEVICES_PATH),
            ],
        )
        login = self.fake.requests[0]["body"]
        self.assertEqual(login["authenticationDetails"]["applicationId"], "MONSTERGEN2")
        self.assertEqual(login["authenticationDetails"]["email"], "owner@example.test")
        self.assertEqual(login["authenticationDetails"]["password"], "s3cret")
        self.assertEqual(login["deviceDetails"]["deviceType"], "phone")
        self.assertTrue(login["deviceDetails"]["deviceId"])

        ticket_request = self.fake.requests[1]
        self.assertEqual(ticket_request["headers"]["Authorization"], "Bearer copilot-ayla-1")
        self.assertEqual(ticket_request["body"], {"applicationId": "MONSTERGEN2"})

        session = self.fake.requests[2]["body"]
        self.assertEqual(session["token"], "ticket-ayla-1")
        self.assertEqual(session["app_id"], client_mod.AYLA_APP_ID)
        self.assertEqual(session["app_secret"], client_mod.AYLA_APP_SECRET)

        self.assertEqual(
            self.fake.requests[3]["headers"]["Authorization"], "auth_token ayla-1"
        )

    def test_session_token_is_cached_between_calls(self) -> None:
        self.add_auth()
        self.fake.add("GET", DEVICES_PATH, 200, devices_payload(DEVICE_ONE))
        client = self.client()

        client.devices("owner@example.test", "s3cret")
        client.devices("owner@example.test", "s3cret")

        self.assertEqual(self.fake.count("POST", LOGIN_PATH), 1)
        self.assertEqual(self.fake.count("POST", TOKEN_PATH), 1)
        self.assertEqual(self.fake.count("GET", DEVICES_PATH), 2)

    def test_expired_session_signs_in_again(self) -> None:
        self.add_auth()
        self.fake.add("GET", DEVICES_PATH, 200, devices_payload(DEVICE_ONE))
        client = self.client()

        client.devices("owner@example.test", "s3cret")
        self.clock.advance(3301)  # 3600s session refreshes five minutes early
        client.devices("owner@example.test", "s3cret")

        self.assertEqual(self.fake.count("POST", LOGIN_PATH), 2)

    def test_changed_password_starts_a_new_session(self) -> None:
        self.add_auth()
        self.fake.add("GET", DEVICES_PATH, 200, devices_payload(DEVICE_ONE))
        client = self.client()

        client.devices("owner@example.test", "old-password")
        client.devices("owner@example.test", "new-password")

        self.assertEqual(self.fake.count("POST", LOGIN_PATH), 2)
        passwords = [
            request["body"]["authenticationDetails"]["password"]
            for request in self.fake.requests
            if request["path"] == LOGIN_PATH
        ]
        self.assertEqual(passwords, ["old-password", "new-password"])

    def test_space_padded_password_is_sent_verbatim(self) -> None:
        self.add_auth()
        self.fake.add("GET", DEVICES_PATH, 200, devices_payload(DEVICE_ONE))
        self.client().devices("owner@example.test", "  padded  ")
        login = self.fake.bodies(LOGIN_PATH)[0]
        self.assertEqual(login["authenticationDetails"]["password"], "  padded  ")

    def test_one_401_refreshes_the_session_and_retries(self) -> None:
        self.add_auth(tokens=("ayla-1", "ayla-2"))
        self.fake.add("GET", DEVICES_PATH, 401, None)
        self.fake.add("GET", DEVICES_PATH, 200, devices_payload(DEVICE_ONE))
        client = self.client()

        devices = client.devices("owner@example.test", "s3cret")

        self.assertEqual([device.dsn for device in devices], ["DSN1"])
        self.assertEqual(self.fake.count("GET", DEVICES_PATH), 2)
        self.assertEqual(self.fake.count("POST", LOGIN_PATH), 2)
        auth_headers = [
            request["headers"]["Authorization"]
            for request in self.fake.requests
            if request["path"] == DEVICES_PATH
        ]
        self.assertEqual(auth_headers, ["auth_token ayla-1", "auth_token ayla-2"])

    def test_second_401_is_reported_as_rejected_credentials(self) -> None:
        self.add_auth()
        self.fake.add("GET", DEVICES_PATH, 401, None)
        self.fake.add("GET", DEVICES_PATH, 401, None)

        with self.assertRaises(client_mod.MonsterCredentialsError) as caught:
            self.client().devices("owner@example.test", "s3cret")

        self.assertEqual(self.fake.count("GET", DEVICES_PATH), 2)
        self.assertNotIn("s3cret", str(caught.exception))
        self.assertNotIn("ayla-1", str(caught.exception))

    def test_rejected_login_backs_off_for_five_minutes(self) -> None:
        self.fake.add("POST", LOGIN_PATH, 401, {"echo": "owner@example.test"})
        client = self.client()

        with self.assertRaises(client_mod.MonsterCredentialsError):
            client.devices("owner@example.test", "s3cret")
        with self.assertRaises(client_mod.MonsterCredentialsError):
            client.devices("owner@example.test", "s3cret")
        self.assertEqual(self.fake.count("POST", LOGIN_PATH), 1)

        self.clock.advance(301)
        with self.assertRaises(client_mod.MonsterCredentialsError):
            client.devices("owner@example.test", "s3cret")
        self.assertEqual(self.fake.count("POST", LOGIN_PATH), 2)

    def test_transient_login_failure_backs_off_for_thirty_seconds(self) -> None:
        self.fake.add("POST", LOGIN_PATH, 503, None)
        client = self.client()

        with self.assertRaises(client_mod.MonsterAPIError):
            client.devices("owner@example.test", "s3cret")
        with self.assertRaises(client_mod.MonsterAPIError):
            client.devices("owner@example.test", "s3cret")
        self.assertEqual(self.fake.count("POST", LOGIN_PATH), 1)

        self.clock.advance(31)
        with self.assertRaises(client_mod.MonsterAPIError):
            client.devices("owner@example.test", "s3cret")
        self.assertEqual(self.fake.count("POST", LOGIN_PATH), 2)

    def test_empty_login_response_uses_transient_backoff(self):
        self.fake.add("POST", LOGIN_PATH, 200, None)
        self.add_auth()
        client = self.client()
        for _ in range(2):
            with self.assertRaises(client_mod.MonsterUpstreamError):
                client.ensure_token("owner@example.test", "fixture")
        self.assertEqual(self.fake.count("POST", LOGIN_PATH), 1)
        self.clock.advance(31)
        self.assertEqual(client.ensure_token("owner@example.test", "fixture"), "ayla-1")

    def test_new_credentials_bypass_a_running_backoff(self) -> None:
        self.fake.add("POST", LOGIN_PATH, 401, None)
        self.add_auth()
        client = self.client()

        with self.assertRaises(client_mod.MonsterCredentialsError):
            client.devices("owner@example.test", "wrong")
        self.fake.add("GET", DEVICES_PATH, 200, devices_payload(DEVICE_ONE))
        client.devices("owner@example.test", "right")

        self.assertEqual(self.fake.count("POST", LOGIN_PATH), 2)


class DatapointTests(MonsterTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.add_auth()
        self.add_default_account()
        self.svc = self.service()

    def test_power_writes_one_int_datapoint(self) -> None:
        self.svc.apply("DSN1", "power", "on")
        self.svc.apply("DSN1", "power", "off")

        self.assertEqual(
            self.datapoints(),
            [
                ("/apiv1/dsns/DSN1/properties/power/datapoints.json", 1),
                ("/apiv1/dsns/DSN1/properties/power/datapoints.json", 0),
            ],
        )

    def test_brightness_drives_the_dimmer_the_mode_uses(self) -> None:
        self.svc.apply("DSN1", "brightness", 55)  # white mode
        self.svc.apply("DSN2", "brightness", 15)  # colour mode

        self.assertEqual(
            self.datapoints(),
            [
                ("/apiv1/dsns/DSN1/properties/brightness/datapoints.json", 55),
                ("/apiv1/dsns/DSN2/properties/color_bright/datapoints.json", 15),
            ],
        )

    def test_brightness_accepts_percent_wording_and_rejects_out_of_range(self) -> None:
        self.svc.apply("DSN1", "brightness", "50 percent")
        self.assertEqual(self.datapoints()[0][1], 50)

        with self.assertRaises(service_mod.MonsterValidationError):
            self.svc.apply("DSN1", "brightness", 101)

    def test_colour_writes_mode_before_the_packed_value(self) -> None:
        self.svc.apply("DSN1", "color", "Red")
        self.svc.apply("DSN1", "color", "#00ff7f")

        self.assertEqual(
            self.datapoints(),
            [
                ("/apiv1/dsns/DSN1/properties/mode/datapoints.json", "color"),
                ("/apiv1/dsns/DSN1/properties/color_select/datapoints.json", 0xFF0000),
                ("/apiv1/dsns/DSN1/properties/mode/datapoints.json", "color"),
                ("/apiv1/dsns/DSN1/properties/color_select/datapoints.json", 0x00FF7F),
            ],
        )

    def test_white_writes_mode_then_kelvin_position(self) -> None:
        self.svc.apply("DSN1", "white", "warm")
        self.svc.apply("DSN1", "white", "5000")

        self.assertEqual(
            self.datapoints(),
            [
                ("/apiv1/dsns/DSN1/properties/mode/datapoints.json", "white"),
                ("/apiv1/dsns/DSN1/properties/color_temp/datapoints.json", 0),
                ("/apiv1/dsns/DSN1/properties/mode/datapoints.json", "white"),
                ("/apiv1/dsns/DSN1/properties/color_temp/datapoints.json", 60),
            ],
        )

    def test_white_rejects_values_outside_the_supported_span(self) -> None:
        with self.assertRaises(service_mod.MonsterValidationError):
            self.svc.apply("DSN1", "white", "8000")

    def test_scene_writes_mode_then_slot(self) -> None:
        self.svc.apply("DSN1", "effect", "dynamic:dyn_pat:3")
        self.assertEqual(
            self.datapoints(),
            [
                ("/apiv1/dsns/DSN1/properties/mode/datapoints.json", "dynamic"),
                ("/apiv1/dsns/DSN1/properties/dyn_pat/datapoints.json", 3),
            ],
        )

    def test_write_is_refused_for_a_dsn_outside_the_account(self) -> None:
        with self.assertRaises(service_mod.MonsterValidationError):
            self.svc.apply("OTHER", "power", "on")


class SceneAndDeviceTests(MonsterTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.add_auth()
        self.add_default_account()

    def test_effects_read_populated_slots_and_ignore_malformed_ones(self) -> None:
        found = service_mod.effects(PROPS_WHITE)
        self.assertEqual(
            [effect.id for effect in found],
            ["DIY:diy_pat:1", "dynamic:dyn_pat:3", "static:st_pat:0"],
        )
        self.assertEqual(
            [effect.name for effect in found],
            ["DIY: My Glow", "Dynamic: Sunset", "Static: Reading"],
        )

    def test_scene_resolution_by_id_name_short_name_and_fragment(self) -> None:
        svc = self.service()
        self.assertEqual(svc.resolve_scene("DSN1", "static:st_pat:0").name, "Static: Reading")
        self.assertEqual(svc.resolve_scene("DSN1", "dynamic: sunset").name, "Dynamic: Sunset")
        self.assertEqual(svc.resolve_scene("DSN1", "my glow").name, "DIY: My Glow")
        self.assertEqual(svc.resolve_scene("DSN1", "read").name, "Static: Reading")

    def test_scene_resolution_refuses_unknown_or_empty_scenes(self) -> None:
        svc = self.service()
        with self.assertRaises(service_mod.MonsterValidationError):
            svc.resolve_scene("DSN1", "nonexistent")
        with self.assertRaises(service_mod.MonsterValidationError):
            svc.resolve_scene("DSN1", "")

        self.fake.add(
            "GET", "/apiv1/dsns/DSN9/properties.json", 200, props_payload({"power": 1})
        )
        with self.assertRaises(service_mod.MonsterValidationError):
            svc.resolve_scene("DSN9", "reading")

    def test_device_list_is_cached_for_a_minute(self) -> None:
        svc = self.service()
        svc.devices()
        svc.devices()
        self.assertEqual(self.fake.count("GET", DEVICES_PATH), 1)

        self.clock.advance(61)
        svc.devices()
        self.assertEqual(self.fake.count("GET", DEVICES_PATH), 2)

    def test_device_resolution_prefers_explicit_names_and_the_pc_bar(self) -> None:
        svc = self.service()
        self.assertEqual(svc.resolve_device("").dsn, "DSN1")  # the bar, not the strip
        self.assertEqual(svc.resolve_device("pc light").dsn, "DSN1")
        self.assertEqual(svc.resolve_device("Desk Strip").dsn, "DSN2")
        self.assertEqual(svc.resolve_device("dsn2").dsn, "DSN2")
        with self.assertRaises(service_mod.MonsterValidationError):
            svc.resolve_device("Bookshelf")

    def test_duplicate_names_and_scene_labels_refuse_writes(self):
        self.fake.replace("GET", DEVICES_PATH, 200,
                          devices_payload(DEVICE_ONE, {**DEVICE_TWO, "product_name": "Desk Bar"}))
        self.fake.replace("GET", "/apiv1/dsns/DSN1/properties.json", 200,
                          props_payload({"st00": '{"n":"Glow"}', "dyn01": '{"n":"Glow"}'}))
        service = self.service()
        with self.assertRaises(service_mod.MonsterValidationError):
            service.resolve_device("Desk Bar")
        with self.assertRaises(service_mod.MonsterValidationError):
            service.resolve_scene("DSN1", "Glow")
        self.assertEqual(self.datapoints(), [])

    def test_two_bar_like_devices_stay_ambiguous(self) -> None:
        self.fake.replace(
            "GET",
            DEVICES_PATH,
            200,
            devices_payload(DEVICE_ONE, {**DEVICE_TWO, "oem_model": "MLB7-2027-WW"}),
        )
        svc = self.service()
        with self.assertRaises(service_mod.MonsterValidationError):
            svc.resolve_device("")

    def test_missing_readings_are_distinct_from_zero(self):
        state = service_mod.device_state({})
        for key in ("on", "kelvin", "brightness", "color"):
            self.assertNotIn(key, state)
        state = service_mod.device_state({"color_temp": 0, "color_select": 0, "brightness": 0})
        self.assertEqual(state["kelvin"], 2700)
        self.assertEqual(state["color"], "#000000")
        self.assertEqual(state["brightness"], 0)

    def test_invalid_active_dimmer_uses_other_reading(self):
        for invalid in (None, "unknown"):
            state = service_mod.device_state(
                {"mode": "color", "color_bright": invalid, "brightness": 80}
            )
            self.assertEqual(state["brightness"], 80)

    def test_list_view_maps_state_and_isolates_a_failing_device(self) -> None:
        self.fake.replace("GET", "/apiv1/dsns/DSN2/properties.json", 500, None)
        view = self.service().view()

        self.assertTrue(view["configured"])
        self.assertEqual(view["status"], "2 lights")
        first, second = view["devices"]
        self.assertEqual(first["name"], "Desk Bar")
        self.assertTrue(first["on"])
        self.assertEqual(first["mode"], "white")
        self.assertEqual(first["brightness"], 72)
        self.assertEqual(first["color"], "#336699")
        self.assertEqual(first["kelvin"], 4600)
        self.assertEqual(
            [scene["name"] for scene in first["scenes"]],
            ["DIY: My Glow", "Dynamic: Sunset", "Static: Reading"],
        )
        self.assertEqual(second["error"], "Monster answered HTTP 500.")
        self.assertNotIn("on", second)


class ToolSurfaceTests(MonsterTestBase):
    def setUp(self) -> None:
        super().setUp()
        self._previous = tools_mod._SERVICE
        self.addCleanup(setattr, tools_mod, "_SERVICE", self._previous)

    def install(self, service: service_mod.MonsterService) -> None:
        tools_mod._SERVICE = service

    def test_registers_six_tools_in_the_monster_toolset(self) -> None:
        class RecordingCtx:
            def __init__(self) -> None:
                self.tools: list[dict[str, Any]] = []

            def register_tool(self, **kwargs) -> None:
                self.tools.append(kwargs)

        ctx = RecordingCtx()
        sys.modules[PACKAGE].register(ctx)

        self.assertEqual(
            [tool["name"] for tool in ctx.tools],
            [
                "monster_list",
                "monster_power",
                "monster_brightness",
                "monster_color",
                "monster_white",
                "monster_scene",
            ],
        )
        for tool in ctx.tools:
            self.assertEqual(tool["toolset"], "monster")
            self.assertEqual(tool["schema"]["name"], tool["name"])
            self.assertIs(tool["check_fn"], tools_mod.check_available)

    def test_missing_profile_environment_disables_every_tool(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(tools_mod.check_available())
        with mock.patch.dict(
            os.environ, {"MONSTER_EMAIL": "owner@example.test", "MONSTER_PASSWORD": ""}
        ):
            self.assertFalse(tools_mod.check_available())
        with mock.patch.dict(
            os.environ, {"MONSTER_EMAIL": "owner@example.test", "MONSTER_PASSWORD": "pw"}
        ):
            self.assertTrue(tools_mod.check_available())

    def test_profile_credentials_trim_only_the_email(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"MONSTER_EMAIL": " owner@example.test ", "MONSTER_PASSWORD": "  pw  "},
        ):
            self.assertEqual(
                service_mod.profile_credentials(), ("owner@example.test", "  pw  ")
            )

    def test_list_reports_not_configured_without_leaking_values(self) -> None:
        self.install(self.service(credentials=None))
        payload = json.loads(tools_mod.handle_monster_list({}))
        self.assertFalse(payload["configured"])
        self.assertEqual(payload["devices"], [])
        self.assertIn("MONSTER_EMAIL", payload["status"])

    def test_power_and_scene_tools_write_through_the_service(self) -> None:
        self.add_auth()
        self.add_default_account()
        self.install(self.service())

        power = json.loads(tools_mod.handle_monster_power({"value": "on"}))
        self.assertTrue(power["success"])
        self.assertEqual(power["device"], "Desk Bar")

        scene = json.loads(tools_mod.handle_monster_scene({"value": "Sunset"}))
        self.assertTrue(scene["success"])
        self.assertEqual(scene["scene"], "Dynamic: Sunset")

        self.assertEqual(
            self.datapoints(),
            [
                ("/apiv1/dsns/DSN1/properties/power/datapoints.json", 1),
                ("/apiv1/dsns/DSN1/properties/mode/datapoints.json", "dynamic"),
                ("/apiv1/dsns/DSN1/properties/dyn_pat/datapoints.json", 3),
            ],
        )

    def test_tool_validation_errors_are_short_and_secret_free(self) -> None:
        self.add_auth()
        self.add_default_account()
        self.install(self.service())

        output = tools_mod.handle_monster_power({"value": "50"})
        payload = json.loads(output)
        self.assertIn("on or off", payload["error"])
        self.assertNotIn("owner@example.test", output)
        self.assertNotIn("s3cret", output)
        self.assertNotIn("ayla-1", output)

    def test_auth_failure_output_does_not_echo_the_upstream_body(self) -> None:
        self.fake.add(
            "POST",
            LOGIN_PATH,
            401,
            {"echo": "s3cret", "email": "owner@example.test"},
        )
        self.install(self.service())

        output = tools_mod.handle_monster_list({})

        self.assertIn("rejected the email or password", output)
        self.assertNotIn("s3cret", output)
        self.assertNotIn("owner@example.test", output)


if __name__ == "__main__":
    unittest.main()
