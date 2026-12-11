#!/usr/bin/env python3
"""Synthetic Wyoming TTS fixture for the T-02 voice fixture.

It speaks no audio. It answers describe and synthesize with a short, valid
16 kHz mono PCM stream so the bridge's real Wyoming client and speaker path are
exercised without the Pocket TTS model. The log records character counts only,
never spoken text.
"""

from __future__ import annotations

import json
import os
import socketserver
import struct
import sys
import threading
import time

LOG = os.environ.get("FAKE_TTS_LOG", "/tmp/fake-tts.jsonl")
_LOCK = threading.Lock()


def log(entry):
    with _LOCK:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def write_event(writer, typ: str, data: dict | None = None, payload: bytes = b"") -> None:
    header: dict = {"type": typ}
    if data:
        header["data"] = data
    if payload:
        header["payload_length"] = len(payload)
    writer.write(json.dumps(header).encode() + b"\n")
    if payload:
        writer.write(payload)
    writer.flush()


def tone(ms: int = 160) -> bytes:
    rate = 16000
    samples = int(rate * ms / 1000)
    return b"".join(struct.pack("<h", 400 if (i // 32) % 2 else -400) for i in range(samples))


class Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        while True:
            line = self.rfile.readline()
            if not line:
                return
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return
            payload_length = int(event.get("payload_length") or 0)
            if payload_length:
                _ = self.rfile.read(payload_length)
            typ = event.get("type")
            if typ == "describe":
                write_event(
                    self.wfile,
                    "info",
                    {
                        "tts": [
                            {
                                "name": "synthetic-tts",
                                "description": "fixture",
                                "installed": True,
                                "languages": ["en"],
                                "voices": [{"name": "alba", "languages": ["en"]}],
                            }
                        ]
                    },
                )
            elif typ == "synthesize":
                text = str((event.get("data") or {}).get("text") or "")
                log({"at": time.time(), "event": "synthesize", "chars": len(text),
                     "cron_reminder": text == "Synthetic cron reminder."})
                write_event(self.wfile, "audio-start", {"rate": 16000, "width": 2, "channels": 1})
                write_event(self.wfile, "audio-chunk", {"rate": 16000, "width": 2, "channels": 1}, tone())
                write_event(self.wfile, "audio-stop")
            elif typ == "voice-warm":
                write_event(self.wfile, "voice-warmed", {"ok": True, "error": ""})
            elif typ == "voice-info":
                write_event(
                    self.wfile,
                    "voice-info-result",
                    {"revision": "fixture", "voices": ["alba"], "dir": "/voices"},
                )
            elif typ in ("audio-start", "detect"):
                continue
            elif typ == "vad-start":
                write_event(self.wfile, "vad-ready")
            elif typ == "audio-chunk":
                write_event(self.wfile, "vad-score", {"probability": 0.0})
            elif typ == "transcribe":
                continue
            elif typ == "audio-stop":
                write_event(self.wfile, "transcript-stop")
            else:
                write_event(self.wfile, "error", {"text": "unsupported event", "code": "fixture"})


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 10200
    with Server(("0.0.0.0", port), Handler) as server:
        print(f"fake-tts listening on {port}", flush=True)
        server.serve_forever()
