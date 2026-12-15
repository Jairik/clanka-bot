"""Loopback Parakeet STT for bare Hermes.

Hermes's command STT provider runs one short-lived command per utterance, so
the model cannot live in that command. This process loads Parakeet TDT 0.6B
v2 (int8, onnx-asr) once and serves it on 127.0.0.1:

    POST /transcribe   body: an audio file (WAV fast path, else ffmpeg)
                       reply: text/plain transcript
    GET  /health       200 once the model is warm

The transcript then goes through the repo's vocabulary corrector
(stt/correct.py) so "Flanker" comes back as "Clanker". Transcripts are never
logged; only durations and whether a correction applied.
"""

from __future__ import annotations

import ctypes
import io
import logging
import os
import subprocess
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

from correct import VocabularyCorrector

LOG = logging.getLogger("clanka-stt")

HOST = os.environ.get("STT_HOST", "127.0.0.1")
PORT = int(os.environ.get("STT_PORT", "8178"))
MODEL = os.environ.get("STT_MODEL", "nemo-parakeet-tdt-0.6b-v2")
MODEL_DIR = os.environ.get("STT_MODEL_DIR") or None
QUANT = os.environ.get("STT_QUANTIZATION", "int8")
# Pi 5 benchmarks favour 3 threads (docs/evidence/pi-stt-benchmark-2026-11-24.md).
THREADS = int(os.environ.get("STT_THREADS", "3"))
VOCAB = Path(os.environ.get("STT_VOCAB", Path(__file__).with_name("vocab.json")))
RATE = 16000
MAX_BYTES = 25 * 1024 * 1024
MAX_SECONDS = 120
_LIBC = ctypes.CDLL("libc.so.6")


def _pcm_from_wav(data: bytes) -> np.ndarray | None:
    """Mono float32 at 16 kHz from a PCM16 WAV, or None if it is not one."""
    try:
        with wave.open(io.BytesIO(data)) as w:
            if w.getsampwidth() != 2:
                return None
            rate, channels = w.getframerate(), w.getnchannels()
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    except (wave.Error, EOFError):
        return None
    audio = pcm.astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    if rate != RATE and audio.size:
        n = max(1, round(audio.size * RATE / rate))
        audio = np.interp(np.linspace(0, audio.size - 1, n), np.arange(audio.size), audio)
    return audio.astype(np.float32)


def _pcm_via_ffmpeg(data: bytes) -> np.ndarray:
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", "pipe:0",
         "-ac", "1", "-ar", str(RATE), "-f", "f32le", "pipe:1"],
        input=data, capture_output=True, timeout=30, check=True)
    return np.frombuffer(out.stdout, dtype=np.float32)


class Engine:
    def __init__(self) -> None:
        import onnx_asr
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = THREADS
        opts.inter_op_num_threads = 1
        # The BFC arena keeps its high-water mark forever: one long clip left
        # the service at ~3 GB RSS. Without it, plus malloc_trim after each
        # request, RSS settles at ~0.73 GB and only peaks ~1.5 GB on a 100 s
        # clip, at the same short-clip latency (pi-stt-memory-2026-12-14.md).
        opts.enable_cpu_mem_arena = False
        t0 = time.monotonic()
        self._model = onnx_asr.load_model(
            MODEL, path=MODEL_DIR, quantization=QUANT,
            sess_options=opts, providers=["CPUExecutionProvider"])
        self._lock = threading.Lock()
        self._fix = VocabularyCorrector.from_path(VOCAB)
        self.transcribe(np.zeros(RATE // 2, dtype=np.float32))  # warm-up run
        LOG.info("loaded %s (%s, %d threads) in %.1fs", MODEL, QUANT, THREADS, time.monotonic() - t0)

    def transcribe(self, audio: np.ndarray) -> str:
        if audio.size == 0:
            return ""
        with self._lock:
            try:
                result = self._model.recognize(np.ascontiguousarray(audio), sample_rate=RATE)
            finally:
                _LIBC.malloc_trim(0)  # hand freed activation buffers back to the OS
        raw = (getattr(result, "text", result) or "").strip()
        fixed = self._fix.apply(raw)
        if fixed.replacements:
            LOG.info("vocab correction applied (%d)", len(fixed.replacements))
        return fixed.text.strip()


ENGINE: Engine | None = None


class Handler(BaseHTTPRequestHandler):
    server_version = "clanka-stt"

    def log_message(self, fmt: str, *args) -> None:  # keep request lines out of the journal
        pass

    def _reply(self, code: int, body: str) -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._reply(200 if ENGINE else 503, "ok\n" if ENGINE else "loading\n")
        else:
            self._reply(404, "not found\n")

    def do_POST(self) -> None:
        if self.path != "/transcribe":
            return self._reply(404, "not found\n")
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_BYTES:
            return self._reply(413, "empty or too large\n")
        data = self.rfile.read(length)
        try:
            audio = _pcm_from_wav(data)
            if audio is None:
                audio = _pcm_via_ffmpeg(data)
        except (subprocess.SubprocessError, OSError):
            return self._reply(415, "could not decode audio\n")
        if audio.size > MAX_SECONDS * RATE:
            return self._reply(413, "audio too long\n")
        t0 = time.monotonic()
        text = ENGINE.transcribe(audio)
        LOG.info("transcribed %.1fs of audio in %.2fs", audio.size / RATE, time.monotonic() - t0)
        self._reply(200, text + "\n")


def main() -> None:
    global ENGINE
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ENGINE = Engine()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    LOG.info("listening on %s:%d", HOST, PORT)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
