#!/usr/bin/env python3
"""Synthetic OpenAI-compatible provider for the T-02 voice fixture.

It never calls a model. Prompts select a scripted stream, and the fixture logs
only markers, message roles and character counts so no transcript content or
credential reaches an artifact.
"""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = os.environ.get("FAKE_PROVIDER_LOG", "/tmp/fake-provider.jsonl")
MODEL = "deepseek-v4.1-flash"
_LOCK = threading.Lock()

SCENARIOS = {
    "QUIET_STREAM": ["Quiet answer begins after the barge-in window. "],
    "SLOW_STREAM": [
        "A measured answer begins here. ",
        "It keeps going while the stream is open. ",
    ],
    "BROWSER_TURN": ["Browser turn complete."],
    "VOICE_TURN": ["Voice turn complete."],
    "WEATHER": ["It is mild in Brooklyn. ", "Rain starts later."],
}


def log(entry):
    with _LOCK:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def user_text(body):
    for message in reversed(body.get("messages") or []):
        if message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return " ".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def choose(body):
    text = user_text(body)
    for marker, sentences in SCENARIOS.items():
        if marker in text:
            return marker, sentences
    return "generic", ["Synthetic answer."]


def chunk(delta, finish=None, model=MODEL):
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        return

    def _json(self, status, body):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path in ("/healthz", "/health"):
            self._json(200, {"status": "ok"})
            return
        if self.path == "/requests":
            entries = []
            try:
                with open(LOG, encoding="utf-8") as handle:
                    entries = [json.loads(line) for line in handle if line.strip()]
            except FileNotFoundError:
                pass
            self._json(200, {"requests": entries})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self.path.endswith("/chat/completions"):
            self._json(404, {"error": "not found"})
            return
        size = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(size))
        except ValueError:
            self._json(400, {"error": "invalid json"})
            return

        marker, sentences = choose(body)
        log(
            {
                "at": time.time(),
                "path": self.path,
                "stream": bool(body.get("stream")),
                "marker": marker,
                "message_roles": [m.get("role") for m in body.get("messages") or []],
                "text_chars": len(user_text(body)),
            }
        )
        if body.get("stream"):
            if marker == "generic" and self._send_reminder_tool(body, stream=True):
                return
            self._stream_text(marker, sentences)
            return
        if marker == "generic" and self._send_reminder_tool(body, stream=False):
            return
        self._answer(body, {"content": "".join(sentences)}, "stop")

    def _answer(self, body, message, finish):
        self._json(
            200,
            {
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": body.get("model") or MODEL,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", **message},
                        "finish_reason": finish,
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    def _send_reminder_tool(self, body, stream):
        if "SPEAK_REMINDER" not in user_text(body):
            return False
        if any(m.get("role") == "tool" for m in body.get("messages", [])):
            return False
        names = {item.get("function", {}).get("name") for item in body.get("tools", [])}
        name = "mcp__voice__speak"
        args = {"text": "Synthetic cron reminder."}
        if name not in names:
            if "tool_call" not in names:
                return False
            args = {"calls": [{"name": name, "arguments": args}]}
            name = "tool_call"
        call = {"id": "call_fixture_reminder", "type": "function", "function": {
            "name": name, "arguments": json.dumps(args),
        }}
        if stream:
            self._stream_start()
            self.wfile.write(("data: " + json.dumps(chunk({"tool_calls": [dict(call, index=0)]})) + "\n\n").encode())
            self.wfile.write(("data: " + json.dumps(chunk({}, finish="tool_calls")) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        else:
            self._answer(body, {"content": None, "tool_calls": [call]}, "tool_calls")
        return True

    def _stream_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _stream_text(self, marker, sentences):
        self._stream_start()
        sent = 0
        started = time.time()
        try:
            self.wfile.write(
                ("data: " + json.dumps(chunk({"role": "assistant", "content": ""})) + "\n\n").encode()
            )
            self.wfile.flush()
            if marker == "QUIET_STREAM":
                time.sleep(1.5)
            for index, sentence in enumerate(sentences):
                pieces = [sentence[i : i + 12] for i in range(0, len(sentence), 12)] or [""]
                for piece in pieces:
                    self.wfile.write(
                        ("data: " + json.dumps(chunk({"content": piece})) + "\n\n").encode()
                    )
                    self.wfile.flush()
                sent += 1
                # Keep the first sentence observable before the second arrives
                # and keep SLOW_STREAM open long enough for a targeted stop.
                if marker == "SLOW_STREAM":
                    time.sleep(4.0)
                elif marker == "WEATHER" and index == 0:
                    time.sleep(0.5)
            self.wfile.write(
                ("data: " + json.dumps(chunk({}, finish="stop")) + "\n\n").encode()
            )
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            log(
                {
                    "at": time.time(),
                    "event": "stream_end",
                    "marker": marker,
                    "sent": sent,
                    "ok": True,
                    "duration": round(time.time() - started, 3),
                }
            )
        except (BrokenPipeError, ConnectionResetError):
            log(
                {
                    "at": time.time(),
                    "event": "stream_end",
                    "marker": marker,
                    "sent": sent,
                    "ok": False,
                    "duration": round(time.time() - started, 3),
                }
            )


if __name__ == "__main__":
    port = int(os.environ.get("FAKE_PROVIDER_PORT", "9000"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
