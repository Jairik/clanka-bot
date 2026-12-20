"""clanka-voice: one local speech server for Hermes Conduit.

Conduit's Classic voice, Local Live and Watch calls can use "your own speech
server": anything speaking the OpenAI Realtime WebSocket dialect. The
conduit_push plugin relays the phone's realtime frames to it from the Hermes
host, so this listens on loopback only:

    WS   /v1/realtime   (or /)   the realtime session
    GET  /health                 200 when clanka-stt and clanka-tts are up

It holds no model. It fronts the two loopback services the Hermes CLI voice
already uses, so the Pi keeps one copy of each model in RAM:

    listen: input_audio_buffer.append -> energy VAD / commit -> clanka-stt
            (Parakeet, :8178) -> conversation.item.input_audio_transcription.completed
    speak:  response.create with text -> clanka-tts (Pocket TTS, :8179)
            -> response.output_audio.delta + transcript events

It is a read-back server, the contract conduit_push's local_live_read_back
expects: a response reads aloud the user text it is given (inline
``response.input`` or the last text item created), and a session.update that
asks for automatic responses (turn_detection.create_response not false) is
refused with code ``realtime_live_unavailable``, so the plugin runs the turns
and Hermes answers. Leave voice.speech_server.drive_turns false.

Audio is PCM16 mono at the session's rate (24 kHz by default). Transcripts
and spoken text are never logged; only durations.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import logging
import os
import re
import secrets
import time
import urllib.error
import urllib.request
import wave
from contextlib import suppress
from typing import Any

import numpy as np
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

LOG = logging.getLogger("clanka-voice")

HOST = os.environ.get("VOICE_HOST", "127.0.0.1")
PORT = int(os.environ.get("VOICE_PORT", "8765"))
STT_URL = os.environ.get("VOICE_STT_URL", "http://127.0.0.1:8178")
TTS_URL = os.environ.get("VOICE_TTS_URL", "http://127.0.0.1:8179")
# Optional: require "Authorization: Bearer <key>" (voice.speech_server.api_key).
API_KEY = os.environ.get("VOICE_API_KEY", "")
MODEL = "clanka-voice"
# Energy VAD: a frame is speech above max(VAD_MIN_RMS, noise floor x gain).
VAD_MIN_RMS = float(os.environ.get("VOICE_VAD_MIN_RMS", "0.01"))
VAD_START_MS = int(os.environ.get("VOICE_VAD_START_MS", "60"))

RATE = 24000
FRAME_MS = 20
MAX_FRAME_BYTES = 1024 * 1024
MAX_UTTERANCE_S = 110  # clanka-stt refuses over 120 s
MIN_COMMIT_MS = 100
CHUNK_MS = 200
MAX_TEXT_CHARS = 5000
STT_TIMEOUT_S = 40
TTS_TIMEOUT_S = 120
_SENTENCE = re.compile(r"(?<=[.!?…;:])\s+")
_PCM_FORMATS = ("pcm16", "audio/pcm")


def _id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


# --- backends ---------------------------------------------------------------


def _post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> bytes:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _healthy(base: str) -> bool:
    try:
        with urllib.request.urlopen(f"{base}/health", timeout=2) as resp:
            return resp.status == 200
    except (OSError, urllib.error.URLError):
        return False


def wav_bytes(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def resample(pcm: bytes, src: int, dst: int) -> bytes:
    if src == dst or not pcm:
        return pcm
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    n = max(1, round(audio.size * dst / src))
    out = np.interp(np.linspace(0, audio.size - 1, n), np.arange(audio.size), audio)
    return np.clip(out, -32768, 32767).astype(np.int16).tobytes()


def transcribe(pcm: bytes, rate: int) -> str:
    data = _post(f"{STT_URL}/transcribe", wav_bytes(pcm, rate), {"Content-Type": "audio/wav"}, STT_TIMEOUT_S)
    return data.decode("utf-8", errors="replace").strip()


def synthesize(text: str, voice: str | None, speed: float, rate: int) -> bytes:
    """PCM16 mono at ``rate`` for one sentence. An unknown voice falls back to
    clanka-tts's default (Hermes's configured voice)."""
    headers = {"Content-Type": "text/plain; charset=utf-8", "X-Rate": f"{speed:.2f}"}
    body = text.encode("utf-8")
    try:
        data = _post(f"{TTS_URL}/synthesize", body, headers | ({"X-Voice": voice} if voice else {}), TTS_TIMEOUT_S)
    except urllib.error.HTTPError as exc:
        if exc.code != 400 or not voice:
            raise
        LOG.warning("voice %r refused by clanka-tts; using its default", voice)
        data = _post(f"{TTS_URL}/synthesize", body, headers, TTS_TIMEOUT_S)
    with wave.open(io.BytesIO(data)) as w:
        src, pcm = w.getframerate(), w.readframes(w.getnframes())
    return resample(pcm, src, rate)


def sentences(text: str) -> list[str]:
    """Text cut at sentence ends, short pieces joined to the next."""
    out: list[str] = []
    held = ""
    for part in _SENTENCE.split(" ".join(text.split())):
        held = f"{held} {part}".strip()
        if len(held) >= 24:
            out.append(held)
            held = ""
    if held:
        out.append(held)
    return out


# --- VAD --------------------------------------------------------------------


class EnergyVad:
    """RMS gate over 20 ms frames with an adaptive noise floor."""

    def __init__(self, rate: int, threshold: float, silence_ms: int) -> None:
        self.frame = rate * FRAME_MS // 1000
        self.gain = 1.5 + 4.0 * min(max(threshold, 0.0), 1.0)
        self.start_frames = max(1, VAD_START_MS // FRAME_MS)
        self.stop_frames = max(1, silence_ms // FRAME_MS)
        self.floor = 0.003
        self.speaking = False
        self.run = 0
        self.pending = np.empty(0, dtype=np.float32)

    def feed(self, pcm: bytes) -> list[tuple[str, int]]:
        """("start" | "stop", sample offset into this chunk) events."""
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        lead = self.pending.size
        audio = np.concatenate((self.pending, audio))
        events: list[tuple[str, int]] = []
        i = 0
        while i + self.frame <= audio.size:
            rms = float(np.sqrt(np.mean(audio[i:i + self.frame] ** 2)))
            loud = rms > max(VAD_MIN_RMS, self.floor * self.gain)
            if not loud and not self.speaking:
                self.floor = 0.95 * self.floor + 0.05 * rms
            if loud != self.speaking:
                self.run += 1
                if self.run >= (self.start_frames if loud else self.stop_frames):
                    self.speaking, self.run = loud, 0
                    events.append(("start" if loud else "stop", i + self.frame - lead))
            else:
                self.run = 0
            i += self.frame
        self.pending = audio[i:]
        return events


# --- session ----------------------------------------------------------------


class Refused(Exception):
    def __init__(self, code: str, message: str, param: str | None = None) -> None:
        super().__init__(message)
        self.code, self.param = code, param


class Session:
    def __init__(self, ws: ServerConnection) -> None:
        self.ws = ws
        self.id = _id("sess")
        self.ga = True  # GA event names until the client shows the beta shape
        self.in_rate = RATE
        self.out_rate = RATE
        self.voice: str | None = None
        self.speed = 1.0
        self.vad_cfg: dict[str, Any] | None = {"type": "server_vad", "threshold": 0.5, "prefix_padding_ms": 300,
                                               "silence_duration_ms": 500, "create_response": False,
                                               "interrupt_response": False}
        self.vad: EnergyVad | None = None
        self.buffer = bytearray()
        self.buffer_ms0 = 0  # stream time of buffer[0]
        self.stream_samples = 0
        self.speech_item: str | None = None
        self.last_item: str | None = None
        self.pending_text = ""
        self.response: asyncio.Task | None = None
        self.stt_lock = asyncio.Lock()
        self._reset_vad()

    # wire

    async def send(self, kind: str, **fields: Any) -> None:
        await self.ws.send(json.dumps({"type": kind, "event_id": _id("event"), **fields}))

    async def error(self, code: str, message: str, param: str | None = None, event_id: str | None = None) -> None:
        await self.send("error", error={"type": "invalid_request_error", "code": code, "message": message,
                                        "param": param, "event_id": event_id})

    def session_body(self) -> dict[str, Any]:
        if self.ga:
            return {"id": self.id, "object": "realtime.session", "type": "realtime", "model": MODEL,
                    "output_modalities": ["audio"],
                    "audio": {"input": {"format": {"type": "audio/pcm", "rate": self.in_rate},
                                        "turn_detection": self.vad_cfg,
                                        "transcription": {"model": "parakeet-tdt-0.6b-v2"}},
                              "output": {"format": {"type": "audio/pcm", "rate": self.out_rate},
                                         "voice": self.voice or "default", "speed": self.speed}}}
        return {"id": self.id, "object": "realtime.session", "model": MODEL, "modalities": ["audio", "text"],
                "input_audio_format": "pcm16", "output_audio_format": "pcm16", "voice": self.voice or "default",
                "speed": self.speed, "turn_detection": self.vad_cfg,
                "input_audio_transcription": {"model": "parakeet-tdt-0.6b-v2"}}

    def _reset_vad(self) -> None:
        cfg = self.vad_cfg
        self.vad = None if cfg is None else EnergyVad(
            self.in_rate, float(cfg.get("threshold", 0.5)), int(cfg.get("silence_duration_ms", 500)))

    def _ms(self, samples: int) -> int:
        return samples * 1000 // self.in_rate

    # session.update

    def apply_update(self, s: dict[str, Any]) -> None:
        ga = "audio" in s or s.get("type") == "realtime"
        audio = s.get("audio") if isinstance(s.get("audio"), dict) else {}
        a_in = audio.get("input") if isinstance(audio.get("input"), dict) else {}
        a_out = audio.get("output") if isinstance(audio.get("output"), dict) else {}
        if "turn_detection" in a_in:
            td, param = a_in["turn_detection"], "session.audio.input.turn_detection.create_response"
        elif "turn_detection" in s:
            td, param = s["turn_detection"], "session.turn_detection.create_response"
        else:
            td, param = ..., None
        if isinstance(td, dict) and td.get("create_response", True) is not False:
            raise Refused("realtime_live_unavailable",
                          "This speech server only listens and reads text aloud; it can't answer by itself. "
                          "Set turn_detection.create_response to false.", param)
        in_rate = self._rate(a_in.get("format"), s.get("input_audio_format"), "input")
        out_rate = self._rate(a_out.get("format"), s.get("output_audio_format"), "output")
        voice = a_out.get("voice", s.get("voice"))
        if isinstance(voice, dict):
            voice = voice.get("id")
        speed = a_out.get("speed", s.get("speed"))
        # Validated; now apply.
        if ga:
            self.ga = True
        elif any(k in s for k in ("input_audio_format", "output_audio_format", "voice", "modalities",
                                  "turn_detection", "input_audio_transcription")):
            self.ga = False
        if td is not ...:
            self.vad_cfg = None if td is None else {
                "type": td.get("type", "server_vad"), "threshold": float(td.get("threshold", 0.5)),
                "prefix_padding_ms": int(td.get("prefix_padding_ms", 300)),
                "silence_duration_ms": int(td.get("silence_duration_ms", 500)),
                "create_response": False, "interrupt_response": td.get("interrupt_response", True) is not False}
        if in_rate:
            self.in_rate = in_rate
        if out_rate:
            self.out_rate = out_rate
        if isinstance(voice, str) and voice.strip():
            self.voice = None if voice.strip() == "default" else voice.strip()
        if isinstance(speed, (int, float)):
            self.speed = min(2.0, max(0.5, float(speed)))
        self._reset_vad()

    @staticmethod
    def _rate(ga_fmt: Any, beta_fmt: Any, side: str) -> int | None:
        if isinstance(ga_fmt, dict):
            if ga_fmt.get("type") not in _PCM_FORMATS:
                raise Refused("unsupported_audio_format", f"Only audio/pcm {side} is supported.",
                              f"session.audio.{side}.format.type")
            rate = int(ga_fmt.get("rate") or RATE)
            if not 8000 <= rate <= 48000:
                raise Refused("unsupported_audio_format", f"{side} rate {rate} is out of range.",
                              f"session.audio.{side}.format.rate")
            return rate
        if beta_fmt is not None and beta_fmt not in _PCM_FORMATS:
            raise Refused("unsupported_audio_format", f"Only pcm16 {side} audio is supported.",
                          f"session.{side}_audio_format")
        return None

    # listening

    async def append(self, pcm: bytes) -> None:
        start = len(self.buffer)
        self.buffer += pcm
        self.stream_samples += len(pcm) // 2
        if self.vad is None:
            return
        for kind, offset in self.vad.feed(pcm):
            at = max(0, start + offset * 2)
            if kind == "start":
                self.speech_item = _id("item")
                await self.send("input_audio_buffer.speech_started", item_id=self.speech_item,
                                audio_start_ms=self.buffer_ms0 + self._ms(at // 2))
                if self.vad_cfg and self.vad_cfg.get("interrupt_response") and self.response:
                    self.response.cancel()
            else:
                await self.send("input_audio_buffer.speech_stopped", item_id=self.speech_item,
                                audio_end_ms=self.buffer_ms0 + self._ms(at // 2))
                await self.commit(self.speech_item, keep_from=at)
                self.speech_item = None
                return
        if self.speech_item is None:
            # Keep only the prefix padding before speech starts.
            keep = self.in_rate * int(self.vad_cfg.get("prefix_padding_ms", 300)) // 1000 * 2
            if len(self.buffer) > keep:
                drop = len(self.buffer) - keep
                del self.buffer[:drop]
                self.buffer_ms0 += self._ms(drop // 2)
        elif len(self.buffer) > MAX_UTTERANCE_S * self.in_rate * 2:
            await self.commit(self.speech_item)
            self.speech_item = _id("item")

    async def commit(self, item_id: str | None, keep_from: int | None = None, event_id: str | None = None) -> None:
        cut = len(self.buffer) if keep_from is None else keep_from
        pcm = bytes(self.buffer[:cut])
        del self.buffer[:cut]
        self.buffer_ms0 += self._ms(cut // 2)
        if self._ms(len(pcm) // 2) < MIN_COMMIT_MS:
            if keep_from is None:
                await self.error("input_audio_buffer_commit_empty", "Not enough audio to commit.", None, event_id)
            return
        item_id = item_id or _id("item")
        previous, self.last_item = self.last_item, item_id
        await self.send("input_audio_buffer.committed", item_id=item_id, previous_item_id=previous)
        item = {"id": item_id, "object": "realtime.item", "type": "message", "role": "user", "status": "completed",
                "content": [{"type": "input_audio", "transcript": None}]}
        if self.ga:
            await self.send("conversation.item.added", previous_item_id=previous, item=item)
            await self.send("conversation.item.done", previous_item_id=previous, item=item)
        else:
            await self.send("conversation.item.created", previous_item_id=previous, item=item)
        asyncio.create_task(self._transcribe(item_id, pcm))

    async def _transcribe(self, item_id: str, pcm: bytes) -> None:
        async with self.stt_lock:  # transcripts arrive in commit order
            t0 = time.monotonic()
            try:
                text = await asyncio.to_thread(transcribe, pcm, self.in_rate)
            except (OSError, urllib.error.URLError) as exc:
                LOG.warning("transcription failed: %s", type(exc).__name__)
                with suppress(ConnectionClosed):
                    await self.send("conversation.item.input_audio_transcription.failed", item_id=item_id,
                                    content_index=0, error={"type": "server_error", "code": "stt_unavailable",
                                                            "message": "clanka-stt did not answer"})
                return
            LOG.info("transcribed %.1fs in %.2fs", len(pcm) / 2 / self.in_rate, time.monotonic() - t0)
            with suppress(ConnectionClosed):
                if text:
                    await self.send("conversation.item.input_audio_transcription.delta", item_id=item_id,
                                    content_index=0, delta=text)
                await self.send("conversation.item.input_audio_transcription.completed", item_id=item_id,
                                content_index=0, transcript=text)

    # speaking

    def item_text(self, item: Any) -> str | None:
        if not isinstance(item, dict) or item.get("type", "message") != "message":
            return None
        content = item.get("content")
        if not isinstance(content, list):
            return None
        parts = [p["text"] for p in content if isinstance(p, dict)
                 and p.get("type") in ("text", "input_text", "output_text") and isinstance(p.get("text"), str)]
        return " ".join(" ".join(parts).split()) if parts else None

    async def create_item(self, frame: dict[str, Any]) -> None:
        item = frame.get("item") if isinstance(frame.get("item"), dict) else {}
        item = {**item, "id": item.get("id") or _id("item"), "object": "realtime.item", "status": "completed"}
        text = self.item_text(item)
        if text is not None:
            self.pending_text = text
        previous, self.last_item = self.last_item, item["id"]
        if self.ga:
            await self.send("conversation.item.added", previous_item_id=previous, item=item)
            await self.send("conversation.item.done", previous_item_id=previous, item=item)
        else:
            await self.send("conversation.item.created", previous_item_id=previous, item=item)

    async def create_response(self, frame: dict[str, Any]) -> None:
        if self.response is not None:
            return await self.error("conversation_already_has_active_response",
                                    "A response is already in progress.", None, frame.get("event_id"))
        params = frame.get("response") if isinstance(frame.get("response"), dict) else {}
        inline = params.get("input")
        if isinstance(inline, list):
            texts = [t for t in map(self.item_text, inline) if t]
            text = texts[-1] if texts else ""
        else:
            text, self.pending_text = self.pending_text, ""
        text = text[:MAX_TEXT_CHARS]
        rid = _id("resp")
        self.response = asyncio.create_task(self._speak(rid, text, params.get("metadata")))

    async def _speak(self, rid: str, text: str, metadata: Any) -> None:
        names = ("response.output_audio", "response.output_audio_transcript") if self.ga else \
            ("response.audio", "response.audio_transcript")
        item_id = _id("item")
        base = {"id": rid, "object": "realtime.response", "metadata": metadata if isinstance(metadata, dict) else None}
        ids = {"response_id": rid, "item_id": item_id, "output_index": 0, "content_index": 0}
        said: list[str] = []
        status = "completed"
        try:
            await self.send("response.created", response={**base, "status": "in_progress", "output": []})
            item = {"id": item_id, "object": "realtime.item", "type": "message", "role": "assistant",
                    "status": "in_progress", "content": []}
            await self.send("response.output_item.added", response_id=rid, output_index=0, item=item)
            await self.send("response.content_part.added", **ids, part={"type": "audio", "transcript": ""})
            t0, total = time.monotonic(), 0
            for sentence in sentences(text):
                pcm = await asyncio.to_thread(synthesize, sentence, self.voice, self.speed, self.out_rate)
                delta = sentence if not said else f" {sentence}"
                said.append(sentence)
                await self.send(f"{names[1]}.delta", **ids, delta=delta)
                step = self.out_rate * 2 * CHUNK_MS // 1000
                for i in range(0, len(pcm), step):
                    await self.send(f"{names[0]}.delta", **ids, delta=base64.b64encode(pcm[i:i + step]).decode())
                total += len(pcm)
            if said:
                LOG.info("spoke %.1fs in %.2fs", total / 2 / self.out_rate, time.monotonic() - t0)
        except asyncio.CancelledError:
            status = "cancelled"
        except (OSError, urllib.error.URLError, wave.Error) as exc:
            LOG.warning("synthesis failed: %s", type(exc).__name__)
            status = "failed"
        finally:
            self.response = None
        transcript = " ".join(said)
        with suppress(ConnectionClosed):
            await self.send(f"{names[0]}.done", **ids)
            await self.send(f"{names[1]}.done", **ids, transcript=transcript)
            part = {"type": "audio", "transcript": transcript}
            await self.send("response.content_part.done", **ids, part=part)
            item = {"id": item_id, "object": "realtime.item", "type": "message", "role": "assistant",
                    "status": "completed" if status == "completed" else "incomplete", "content": [part]}
            await self.send("response.output_item.done", response_id=rid, output_index=0, item=item)
            details = None if status == "completed" else {"type": status, "reason": "client_cancelled"
                                                          if status == "cancelled" else "server_error"}
            await self.send("response.done", response={**base, "status": status, "status_details": details,
                                                       "output": [item]})

    # dispatch

    async def handle(self, frame: dict[str, Any]) -> None:
        kind, eid = frame.get("type"), frame.get("event_id")
        if kind == "session.update":
            session = frame.get("session") if isinstance(frame.get("session"), dict) else {}
            try:
                self.apply_update(session)
            except Refused as exc:
                return await self.error(exc.code, str(exc), exc.param, eid)
            await self.send("session.updated", session=self.session_body())
        elif kind == "input_audio_buffer.append":
            try:
                pcm = base64.b64decode(frame.get("audio") or "", validate=True)
            except (binascii.Error, ValueError):
                return await self.error("invalid_audio", "audio is not base64.", "audio", eid)
            await self.append(pcm[: len(pcm) - len(pcm) % 2])
        elif kind == "input_audio_buffer.commit":
            await self.commit(self.speech_item, event_id=eid)
            self.speech_item = None
            self._reset_vad()
        elif kind == "input_audio_buffer.clear":
            self.buffer.clear()
            self.speech_item = None
            self._reset_vad()
            await self.send("input_audio_buffer.cleared")
        elif kind == "conversation.item.create":
            await self.create_item(frame)
        elif kind == "conversation.item.delete":
            await self.send("conversation.item.deleted", item_id=frame.get("item_id"))
        elif kind == "conversation.item.truncate":
            await self.send("conversation.item.truncated", item_id=frame.get("item_id"),
                            content_index=frame.get("content_index", 0), audio_end_ms=frame.get("audio_end_ms", 0))
        elif kind == "response.create":
            await self.create_response(frame)
        elif kind == "response.cancel":
            if self.response is None:
                return await self.error("response_cancel_not_active", "No response to cancel.", None, eid)
            self.response.cancel()
        elif kind == "output_audio_buffer.clear":
            await self.send("output_audio_buffer.cleared")
        else:
            await self.error("unknown_event", f"Unsupported event {str(kind)[:64]!r}.", "type", eid)

    async def run(self) -> None:
        await self.send("session.created", session=self.session_body())
        try:
            async for message in self.ws:
                if isinstance(message, bytes):
                    await self.error("invalid_event", "Send JSON text frames.")
                    continue
                try:
                    frame = json.loads(message)
                except ValueError:
                    await self.error("invalid_json", "The frame is not JSON.")
                    continue
                if isinstance(frame, dict):
                    await self.handle(frame)
        except ConnectionClosed:
            pass
        finally:
            if self.response:
                self.response.cancel()


# --- server -----------------------------------------------------------------


async def process_request(connection: ServerConnection, request: Request) -> Response | None:
    path = request.path.split("?", 1)[0]
    if path == "/health":
        stt, tts = await asyncio.gather(asyncio.to_thread(_healthy, STT_URL), asyncio.to_thread(_healthy, TTS_URL))
        ok = stt and tts
        body = "ok\n" if ok else f"stt={'ok' if stt else 'down'} tts={'ok' if tts else 'down'}\n"
        return connection.respond(200 if ok else 503, body)
    if path not in ("/", "/v1/realtime"):
        return connection.respond(404, "not found\n")
    if API_KEY:
        auth = request.headers.get("Authorization", "")
        if not secrets.compare_digest(auth.encode(), f"Bearer {API_KEY}".encode()):
            return connection.respond(401, "unauthorized\n")
    return None


async def handler(ws: ServerConnection) -> None:
    LOG.info("session opened")
    await Session(ws).run()
    LOG.info("session closed")


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    async with serve(handler, HOST, PORT, process_request=process_request, max_size=MAX_FRAME_BYTES,
                     server_header="clanka-voice") as server:
        LOG.info("listening on ws://%s:%d/v1/realtime", HOST, PORT)
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
