"""Streamable-HTTP MCP surface for the resident lights service.

The protocol is the same small stateless implementation the voice speaker MCP
uses: JSON-RPC over POST, bearer authentication, ``tools/list`` and
``tools/call``. Four tools: list the saved controllers, send one operation,
list the saved web-page presets and apply one preset by name. There is no
scan tool, so a model cannot enumerate nearby devices.

The service is private by construction: Compose attaches it only to the
internal ``core-lights`` network, and a bearer of at least 16 bytes is
required. A missing token or an empty device list leaves the endpoint disabled
and the health check green, so a plain stack deploy does not flap.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import math
import os
import signal
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs

from . import protocol
from .audio import AudioProbe, DEFAULT_SINK
from .ble import BleSessions
from . import presets as preset_lib
from .effects import EffectEngine, EffectsError
from .presets import PresetStore
from .service import LightService, LightsError, parse_devices, parse_openrgb
from .web import handle_web

VERSION = "1.0.0"
MAX_BODY = 1 << 20
SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18"}
LATEST_PROTOCOL = "2025-03-26"

TOOLS = [
    {
        "name": "lights_list",
        "description": "List the saved BLE and OpenRGB lights and the last command result.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "lights_set",
        "description": (
            "Send one operation to a saved light: power on/off, color #rrggbb, "
            "brightness 0-100, or rainbow/pulse/strobe mode (BLE only). Omit "
            "device for all lights. Controllers do not report physical state."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": {"type": "string", "description": "Saved light name, or omit for all."},
                "operation": {"type": "string", "enum": ["power", "color", "brightness", "mode"]},
                "value": {
                    "type": "string",
                    "description": "on/off, #rrggbb, 0-100, or rainbow/pulse/strobe.",
                },
            },
            "required": ["operation", "value"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lights_presets",
        "description": "List the user's saved light presets (scenes) from the Lights page.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "lights_apply_preset",
        "description": (
            "Apply a saved light preset (scene) by exact name. Call lights_presets "
            "first if you are unsure of the name."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Exact saved preset name."}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
]

log = logging.getLogger("lights")


def bearer_ok(header: str, token: str) -> bool:
    prefix = "Bearer "
    if not header.startswith(prefix):
        return False
    got = header[len(prefix) :]
    return len(got) == len(token) and hmac.compare_digest(got.encode(), token.encode())


def rpc_result(request_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def rpc_error(request_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def tool_text(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


class LightsMcp:
    def __init__(self, service: LightService, token: str, store: Optional[PresetStore] = None) -> None:
        self.service = service
        self.token = token
        self.store = store or PresetStore(None)

    def initialize(self, params: dict) -> dict:
        requested = str(params.get("protocolVersion", "")).strip() if isinstance(params, dict) else ""
        if requested not in SUPPORTED_PROTOCOLS:
            requested = LATEST_PROTOCOL
        return {
            "protocolVersion": requested,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "clanka-lights", "version": VERSION},
        }

    async def call_tool(self, params: dict) -> dict:
        if not isinstance(params, dict):
            raise ValueError("invalid tools/call params")
        name = params.get("name", "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise ValueError("invalid tools/call params")
        if name == "lights_list":
            return tool_text(self.service.describe())
        if name == "lights_set":
            operation = args.get("operation")
            value = args.get("value")
            device = args.get("device", "")
            if not isinstance(operation, str) or not isinstance(value, str) or not isinstance(device, str):
                return tool_text("operation and value must be strings", True)
            try:
                return tool_text(await self.service.apply(device, operation, value))
            except LightsError as exc:
                return tool_text(str(exc), True)
        if name == "lights_presets":
            if not self.store.enabled:
                return tool_text("Presets are unavailable: LIGHTS_STATE_DIR is not configured.", True)
            presets = self.store.load()
            return tool_text(json.dumps({"presets": presets}, ensure_ascii=False))
        if name == "lights_apply_preset":
            preset_name = args.get("name")
            if not isinstance(preset_name, str) or not preset_name.strip():
                return tool_text("name must be a non-empty string", True)
            if not self.store.enabled:
                return tool_text("Presets are unavailable: LIGHTS_STATE_DIR is not configured.", True)
            preset = next((p for p in self.store.load() if p["name"] == preset_name), None)
            if preset is None:
                return tool_text(f"unknown preset: {preset_name}", True)
            ok, text = await preset_lib.apply(self.service, preset)
            return tool_text(text, not ok)
        raise KeyError(name)

    async def dispatch(self, raw: Any) -> tuple[Optional[dict], bool]:
        """Return (response, is_request). A notification returns (None, False)."""
        if not isinstance(raw, dict):
            return rpc_error(None, -32700, "parse error"), True
        request_id = raw.get("id")
        # JSON-RPC 2.0 requires the version marker on every request. A missing
        # or different value is an invalid request, not a tool failure.
        if raw.get("jsonrpc") != "2.0":
            return rpc_error(request_id, -32600, "Invalid Request"), True
        method = raw.get("method")
        if not isinstance(method, str) or not method:
            return rpc_error(request_id, -32600, "invalid request"), True
        is_notification = request_id is None
        params = raw.get("params") or {}
        result: Any = None
        error: Optional[dict] = None
        try:
            if method == "initialize":
                result = self.initialize(params if isinstance(params, dict) else {})
            elif method.startswith("notifications/"):
                return None, False
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                try:
                    result = await self.call_tool(params)
                except KeyError:
                    return rpc_error(request_id, -32602, "unknown tool"), True
                except ValueError as exc:
                    return rpc_error(request_id, -32602, str(exc)), True
            else:
                error = {"code": -32601, "message": "method not found"}
        except Exception:  # noqa: BLE001 - never leak a traceback to the client
            log.exception("lights: tool call failed")
            error = {"code": -32603, "message": "internal error"}
        if is_notification:
            return None, False
        response = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            response["error"] = error
        else:
            response["result"] = result
        return response, True


async def read_request(reader: asyncio.StreamReader) -> Optional[tuple[str, str, dict[str, str], bytes]]:
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return None
    lines = head.decode("latin-1").split("\r\n")
    try:
        method, target, _ = lines[0].split(" ", 2)
    except ValueError:
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        headers[name.strip().lower()] = value.strip()
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError:
        return None
    if length < 0:
        return None
    if length > MAX_BODY:
        raise OverflowError("payload too large")
    body = await reader.readexactly(length) if length else b""
    return method, target, headers, body


async def send(writer: asyncio.StreamWriter, status: int, body: bytes = b"", content_type: str = "application/json") -> None:
    reason = {200: "OK", 202: "Accepted", 204: "No Content", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed", 413: "Payload Too Large", 415: "Unsupported Media Type", 500: "Internal Server Error", 503: "Service Unavailable"}.get(status, "Error")
    headers = [
        f"HTTP/1.1 {status} {reason}",
        f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}",
        "Connection: close",
    ]
    if status == 401:
        headers.append('WWW-Authenticate: Bearer realm="clanka-lights"')
    writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("latin-1") + body)
    await writer.drain()
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:  # noqa: BLE001
        pass


def parse_json_object(body: bytes) -> dict:
    try:
        value = json.loads(body or b"null")
    except (ValueError, RecursionError) as exc:
        raise EffectsError("invalid JSON") from exc
    if not isinstance(value, dict):
        raise EffectsError("invalid request")
    return value


async def handle_effects(
    writer: asyncio.StreamWriter,
    method: str,
    path: str,
    query: str,
    headers: dict[str, str],
    body: bytes,
    mcp: Optional[LightsMcp],
    token: str,
) -> None:
    if mcp is None:
        await send(writer, 503, b'{"error":"lights integration disabled"}')
        return
    engine = getattr(mcp.service, "effects", None)
    if engine is None:
        await send(writer, 503, b'{"error":"lights integration disabled"}')
        return
    if not bearer_ok(headers.get("authorization", ""), token):
        await send(writer, 401, b'{"error":"unauthorized"}')
        return
    try:
        if path == "/v1/effects":
            if method != "GET":
                await send(writer, 405, b'{"error":"method not allowed"}')
                return
            await send(writer, 200, json.dumps(engine.snapshot()).encode())
            return
        if path == "/v1/prepare":
            if method != "POST":
                await send(writer, 405, b'{"error":"method not allowed"}')
                return
            args = parse_json_object(body)
            seconds = args.get("seconds")
            if (
                isinstance(seconds, bool)
                or not isinstance(seconds, (int, float))
                or not math.isfinite(seconds)
                or not 1 <= seconds <= 600
            ):
                raise EffectsError("seconds must be 1-600")
            addresses = [
                item.address for item in mcp.service.devices if item.protocol in protocol.PROTOCOLS
            ]
            await mcp.service.sessions.hold(addresses, float(seconds))
            await send(writer, 200, b'{"ok":true}')
            return
        owner = path[len("/v1/effects/") :]
        if method == "PUT":
            args = parse_json_object(body)
            result = await engine.put(owner, args)
            await send(writer, 200, json.dumps(result).encode())
            return
        if method == "DELETE":
            restore = None
            params = parse_qs(query, keep_blank_values=True)
            if "restore" in params:
                values = params["restore"]
                if len(values) != 1:
                    raise EffectsError("invalid restore")
                restore = values[0]
            result = await engine.delete(owner, restore)
            await send(writer, 200, json.dumps(result).encode())
            return
        await send(writer, 405, b'{"error":"method not allowed"}')
    except EffectsError as exc:
        await send(writer, 400, json.dumps({"error": str(exc)}).encode())


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, mcp: Optional[LightsMcp], token: str) -> None:
    try:
        try:
            async with asyncio.timeout(5):
                request = await read_request(reader)
        except OverflowError:
            await send(writer, 413, b'{"error":"payload too large"}')
            return
        except (TimeoutError, asyncio.IncompleteReadError, ConnectionError):
            return
        if request is None:
            return
        method, target, headers, body = request
        path, _, query = target.partition("?")
        if path == "/healthz" and method == "GET":
            enabled = mcp is not None
            payload = json.dumps({"status": "ok", "enabled": enabled}).encode()
            await send(writer, 200, payload)
            return
        if path == "/v1/prepare" or path == "/v1/effects" or path.startswith("/v1/effects/"):
            await handle_effects(writer, method, path, query, headers, body, mcp, token)
            return
        if path != "/mcp":
            await send(writer, 404, b'{"error":"not found"}')
            return
        if mcp is None:
            await send(writer, 503, b'{"error":"lights integration disabled"}')
            return
        if not bearer_ok(headers.get("authorization", ""), token):
            await send(writer, 401, b'{"error":"unauthorized"}')
            return
        if method == "GET":
            await send(writer, 405, b'{"error":"method not allowed"}')
            return
        if method == "DELETE":
            await send(writer, 204)
            return
        if method != "POST":
            await send(writer, 405, b'{"error":"method not allowed"}')
            return
        try:
            payload = json.loads(body or b"null")
        except json.JSONDecodeError:
            await send(writer, 200, json.dumps(rpc_error(None, -32700, "parse error")).encode())
            return
        if isinstance(payload, list):
            responses = []
            for item in payload:
                response, is_request = await mcp.dispatch(item)
                if is_request and response is not None:
                    responses.append(response)
            if not responses:
                await send(writer, 202)
            else:
                await send(writer, 200, json.dumps(responses).encode())
            return
        response, is_request = await mcp.dispatch(payload)
        if not is_request:
            await send(writer, 202)
            return
        await send(writer, 200, json.dumps(response).encode())
    except Exception:  # noqa: BLE001 - one bad connection must not stop the server
        log.exception("lights: request failed")
        try:
            await send(writer, 500, b'{"error":"internal error"}')
        except Exception:  # noqa: BLE001
            pass
    finally:
        writer.close()


def split_addr(addr: str) -> tuple[str, int]:
    host, _, port_text = addr.rpartition(":")
    return host or "0.0.0.0", int(port_text)


async def serve(
    addr: str,
    token: str,
    devices_raw: str,
    openrgb_raw: str,
    idle_s: float,
    enabled: bool,
    web_addr: str = "",
    state_dir: str = "",
    retry_ttl: float = 600.0,
    audio_sink: str = DEFAULT_SINK,
) -> None:
    host, port = split_addr(addr)
    service: Optional[LightService] = None
    mcp: Optional[LightsMcp] = None
    effects: Optional[EffectEngine] = None
    probe = AudioProbe(audio_sink)
    store = PresetStore(Path(state_dir) / "presets.json" if state_dir else None)
    if enabled:
        devices = parse_devices(devices_raw) + parse_openrgb(openrgb_raw)
        if len(devices) > 20:
            raise LightsError("at most 20 lights")
        sessions = BleSessions(idle_s=idle_s, is_audio_playing=probe.playing)
        service = LightService(devices, sessions, retry_ttl=retry_ttl)
        baseline_path = Path(state_dir) / "baseline.json" if state_dir else None
        effects = EffectEngine(service, store, baseline_path)
        mcp = LightsMcp(service, token, store)
    server = await asyncio.start_server(
        lambda r, w: handle(r, w, mcp, token), host=host, port=port, limit=MAX_BODY + 65536
    )
    web = None
    if web_addr:
        web_host, web_port = split_addr(web_addr)
        web = await asyncio.start_server(
            lambda r, w: handle_web(r, w, service, store), host=web_host, port=web_port, limit=MAX_BODY + 65536
        )
        log.info("lights: web page listening addr=%s", web_addr)
    expiry = asyncio.create_task(service.sessions.run_idle_expiry()) if service else None
    keepalive = None
    if service and idle_s <= 0:
        ble = [d.address for d in service.devices if d.protocol in protocol.PROTOCOLS]
        keepalive = asyncio.create_task(service.sessions.maintain(ble))
        log.info("lights: keeping %d BLE light(s) connected", len(ble))
        if audio_sink:
            log.info("lights: background reconnects yield while %s is RUNNING", audio_sink)
    retries = asyncio.create_task(service.run_retries()) if service else None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signame in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signame, stop.set)
        except NotImplementedError:  # pragma: no cover - non-Unix
            pass
    log.info(
        "lights: MCP listening addr=%s enabled=%s devices=%d",
        addr,
        enabled,
        len(service.devices) if service else 0,
    )
    async with server:
        await stop.wait()
    if web:
        web.close()
        await web.wait_closed()
    for task in (expiry, keepalive, retries):
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    if effects:
        await effects.close()
    if service:
        await service.sessions.close_all()
    log.info("lights: stopped")


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LIGHTS_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    token = os.environ.get("LIGHTS_MCP_TOKEN", "").strip()
    devices = os.environ.get("LIGHTS_DEVICES", "").strip()
    if devices.startswith("@"):
        devices = Path(devices[1:]).read_text(encoding="utf-8")
    openrgb = os.environ.get("LIGHTS_OPENRGB_DEVICES", "").strip()
    if openrgb.startswith("@"):
        openrgb = Path(openrgb[1:]).read_text(encoding="utf-8")
    addr = os.environ.get("LIGHTS_MCP_ADDR", ":8790")
    # Optional browser page; empty keeps it off. See web.py for its trust model.
    web_addr = os.environ.get("LIGHTS_WEB_ADDR", "").strip()
    # Writable directory for web presets; empty hides the presets panel.
    state_dir = os.environ.get("LIGHTS_STATE_DIR", "").strip()
    # Seconds a failed BLE command keeps retrying in the background; 0 disables.
    try:
        retry_ttl = float(os.environ.get("LIGHTS_RETRY_TTL", "600"))
    except ValueError:
        retry_ttl = 600.0
    try:
        idle_s = float(os.environ.get("LIGHTS_IDLE_SECONDS", "60"))
    except ValueError:
        idle_s = 60.0
    # The Echo's Pulse sink; empty disables the audio pause (fail open).
    audio_sink = os.environ.get("LIGHTS_AUDIO_SINK", DEFAULT_SINK).strip()
    # Never expose an unauthenticated endpoint: a short token leaves it off.
    opted_in = os.environ.get("CLANKA_LIGHTS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
    enabled = opted_in and len(token) >= 16 and bool(devices or openrgb)
    if not enabled:
        log.info("lights: MCP disabled until opt-in, bearer and device list are configured")
    try:
        asyncio.run(
            serve(addr, token, devices, openrgb, idle_s, enabled, web_addr, state_dir, retry_ttl, audio_sink)
        )
    except (OSError, ValueError, LightsError) as exc:
        log.error("lights: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
