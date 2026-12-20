"""clanka-voice against fake clanka-stt/clanka-tts, over a real WebSocket.

Run: python -m pytest deploy/hermes/voice  (needs websockets, numpy, pytest)
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pytest
from websockets.asyncio.client import connect

sys.path.insert(0, str(Path(__file__).parent))


class _Fake(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok\n")

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/transcribe":
            self.server.seen.append(len(body))
            out, ctype = b"hey clanker\n", "text/plain"
        else:
            if self.headers.get("X-Voice") == "nope":
                self.send_response(400)
                self.end_headers()
                return
            self.server.said.append(body.decode())
            srv = importlib.import_module("server")
            out, ctype = srv.wav_bytes(b"\x01\x00" * 2400, 24000), "audio/wav"  # 0.1 s
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture
def voice(monkeypatch):
    fake = ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
    fake.seen, fake.said = [], []
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{fake.server_port}"
    monkeypatch.setenv("VOICE_STT_URL", url)
    monkeypatch.setenv("VOICE_TTS_URL", url)
    sys.modules.pop("server", None)
    srv = importlib.import_module("server")
    yield srv, fake
    fake.shutdown()


async def _serve(srv):
    from websockets.asyncio.server import serve
    return await serve(srv.handler, "127.0.0.1", 0, process_request=srv.process_request)


async def _until(ws, kind, seen=None):
    while True:
        frame = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if seen is not None:
            seen.append(frame["type"])
        if frame["type"] == kind:
            return frame


def _pcm(seconds: float, amp: float) -> bytes:
    n = int(24000 * seconds)
    t = np.arange(n) / 24000
    return (np.sin(2 * np.pi * 220 * t) * amp * 32767).astype(np.int16).tobytes()


def test_refuses_automatic_responses_like_a_read_back_server(voice):
    srv, _ = voice

    async def go():
        server = await _serve(srv)
        port = server.sockets[0].getsockname()[1]
        async with connect(f"ws://127.0.0.1:{port}/v1/realtime") as ws:
            created = await _until(ws, "session.created")
            assert created["session"]["model"] == "clanka-voice"
            await ws.send(json.dumps({"type": "session.update", "session": {
                "type": "realtime", "audio": {"input": {"turn_detection": {"type": "server_vad"}}}}}))
            err = await _until(ws, "error")
            assert err["error"]["code"] == "realtime_live_unavailable"
            assert err["error"]["param"] == "session.audio.input.turn_detection.create_response"
            await ws.send(json.dumps({"type": "session.update", "session": {
                "type": "realtime", "audio": {"input": {"turn_detection": {"type": "server_vad",
                                                                           "create_response": False}}}}}))
            await _until(ws, "session.updated")
        server.close()

    asyncio.run(go())


def test_vad_turn_is_transcribed(voice):
    srv, fake = voice

    async def go():
        server = await _serve(srv)
        port = server.sockets[0].getsockname()[1]
        async with connect(f"ws://127.0.0.1:{port}/v1/realtime") as ws:
            await _until(ws, "session.created")
            audio = _pcm(0.5, 0.0005) + _pcm(1.0, 0.3) + _pcm(0.8, 0.0005)
            for i in range(0, len(audio), 4800):
                await ws.send(json.dumps({"type": "input_audio_buffer.append",
                                          "audio": base64.b64encode(audio[i:i + 4800]).decode()}))
            seen: list[str] = []
            done = await _until(ws, "conversation.item.input_audio_transcription.completed", seen)
            assert done["transcript"] == "hey clanker"
            assert seen.index("input_audio_buffer.speech_started") < seen.index("input_audio_buffer.committed")
            # About 1 s of speech plus 0.3 s of prefix padding and the stop delay, not the leading silence.
            assert 1.0 * 48000 < fake.seen[0] < 1.9 * 48000
        server.close()

    asyncio.run(go())


def test_reads_back_inline_text_with_ga_names(voice):
    srv, fake = voice

    async def go():
        server = await _serve(srv)
        port = server.sockets[0].getsockname()[1]
        async with connect(f"ws://127.0.0.1:{port}/") as ws:
            await _until(ws, "session.created")
            item = {"type": "message", "role": "user",
                    "content": [{"type": "input_text", "text": "The lights are off. Anything else?"}]}
            await ws.send(json.dumps({"type": "response.create", "response": {
                "conversation": "none", "input": [item], "metadata": {"conduit": "say"}}}))
            seen: list[str] = []
            done = await _until(ws, "response.done", seen)
            assert done["response"]["status"] == "completed"
            assert done["response"]["metadata"] == {"conduit": "say"}
            assert "response.output_audio.delta" in seen and "response.audio.delta" not in seen
            assert done["response"]["output"][0]["content"][0]["transcript"] == "The lights are off. Anything else?"
            assert fake.said == ["The lights are off. Anything else?"]
        server.close()

    asyncio.run(go())


def test_beta_item_then_response_and_unknown_voice_falls_back(voice):
    srv, fake = voice

    async def go():
        server = await _serve(srv)
        port = server.sockets[0].getsockname()[1]
        async with connect(f"ws://127.0.0.1:{port}/v1/realtime") as ws:
            await _until(ws, "session.created")
            await ws.send(json.dumps({"type": "session.update", "session": {
                "voice": "nope", "turn_detection": None, "input_audio_format": "pcm16"}}))
            await _until(ws, "session.updated")
            await ws.send(json.dumps({"type": "conversation.item.create", "item": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": "Hi."}]}}))
            await _until(ws, "conversation.item.created")
            await ws.send(json.dumps({"type": "response.create"}))
            seen: list[str] = []
            done = await _until(ws, "response.done", seen)
            assert done["response"]["status"] == "completed"
            assert "response.audio.delta" in seen
            assert fake.said == ["Hi."]
        server.close()

    asyncio.run(go())


def test_health(voice):
    srv, _ = voice

    async def go():
        server = await _serve(srv)
        port = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
        line = await reader.readline()
        writer.close()
        server.close()
        return line

    assert b"200" in asyncio.run(go())
