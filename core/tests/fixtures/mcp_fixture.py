#!/usr/bin/env python3
"""A tiny streamable-HTTP MCP fixture for the T-04 auth/tool-surface checks.

This is not a GitHub implementation. It answers the MCP handshake and exposes
one read tool and two write tools so the real Hermes client can prove that:
  - the configured bearer reaches the server,
  - X-MCP-Readonly / X-MCP-Tools are sent, and
  - Hermes only registers the include list from config.yaml.

Every request is logged as one JSON line with the header names and a redacted
Authorization value. No real credential or network destination is involved.
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "github-fixture-token-0123456789"

TOOLS = [
    {
        "name": "get_me",
        "description": "Synthetic authenticated user.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_file_contents",
        "description": "Synthetic file read.",
        "inputSchema": {
            "type": "object",
            "properties": {"owner": {"type": "string"}, "repo": {"type": "string"}, "path": {"type": "string"}},
            "required": ["owner", "repo", "path"],
        },
    },
    {
        "name": "delete_repository",
        "description": "Write tool that must never be registered by Hermes.",
        "inputSchema": {"type": "object", "properties": {"owner": {"type": "string"}, "repo": {"type": "string"}}},
    },
    {
        "name": "merge_pull_request",
        "description": "Write tool that must never be registered by Hermes.",
        "inputSchema": {"type": "object", "properties": {"owner": {"type": "string"}, "repo": {"type": "string"}}},
    },
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003 - keep stdout for the fixture log
        pass

    def record(self):
        auth = self.headers.get("Authorization", "")
        print(
            json.dumps(
                {
                    "method": self.command,
                    "path": self.path,
                    "authorization": "Bearer <redacted>" if auth.startswith("Bearer ") else auth,
                    "readonly": self.headers.get("X-MCP-Readonly"),
                    "tools": self.headers.get("X-MCP-Tools"),
                }
            ),
            flush=True,
        )

    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path.split("?")[0] == "/healthz":
            self.send_json(200, {"status": "ok"})
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        self.record()
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.send_json(401, {"error": "unauthorized"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        try:
            request = json.loads(self.rfile.read(length) or b"null")
        except json.JSONDecodeError:
            self.send_json(200, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            return
        if not isinstance(request, dict):
            self.send_json(200, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            return
        method = request.get("method")
        request_id = request.get("id")
        if request_id is None:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if method == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "t04-mcp-fixture", "version": "1.0.0"},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            params = request.get("params") or {}
            name = params.get("name")
            if name == "get_me":
                result = {"content": [{"type": "text", "text": "synthetic-owner"}], "isError": False}
            elif name == "get_file_contents":
                result = {"content": [{"type": "text", "text": "synthetic-file"}], "isError": False}
            else:
                result = {"content": [{"type": "text", "text": "write tools are not exposed"}], "isError": True}
        elif method == "ping":
            result = {}
        else:
            self.send_json(200, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "method not found"}})
            return
        self.send_json(200, {"jsonrpc": "2.0", "id": request_id, "result": result})


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        return 0
    server = ThreadingHTTPServer(("0.0.0.0", 8099), Handler)
    print("t04 mcp fixture listening on :8099", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
