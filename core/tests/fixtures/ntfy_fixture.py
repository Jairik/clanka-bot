#!/usr/bin/env python3
"""Controlled ntfy endpoint for the T-04 native-delivery fixture.

It implements only what the bundled Hermes ntfy platform uses for an outbound
message: POST /<topic> with text/plain, optional Authorization, X-Tags and
X-Markdown. Every publish is logged with the credential redacted. Nothing
leaves the local Docker network.
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def do_GET(self):  # noqa: N802
        if self.path.split("?")[0] == "/healthz":
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8", "replace")
        auth = self.headers.get("Authorization", "")
        print(
            json.dumps(
                {
                    "path": self.path,
                    "authorization": "Bearer <redacted>" if auth.startswith("Bearer ") else auth,
                    "tags": self.headers.get("X-Tags"),
                    "markdown": self.headers.get("X-Markdown"),
                    "body": body,
                }
            ),
            flush=True,
        )
        payload = b'{"id":"t04-fixture-message","topic":"fixture"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        return 0
    server = ThreadingHTTPServer(("0.0.0.0", 8098), Handler)
    print("t04 ntfy fixture listening on :8098", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
