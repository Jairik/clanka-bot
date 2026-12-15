"""Small HTTP client for ``alarmd``, shared by the Hermes plugin and the ``alarm`` CLI."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

from . import settings as settings_mod

NOT_RUNNING = ("the alarm daemon isn't running. Start it with `sudo systemctl enable --now hermes-alarm` "
               "(or run `alarm daemon` in a terminal)")


class DaemonDown(ConnectionError):
    pass


class ApiError(RuntimeError):
    pass


def seg(value: object) -> str:
    """One URL path segment: labels can hold spaces, slashes, "?" or non-ASCII."""
    return urllib.parse.quote(str(value), safe="")


class Client:
    def __init__(self, url: Optional[str] = None, timeout: float = 10.0):
        self.url = (url or settings_mod.daemon_url()).rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body: Any = None, *, raw: Optional[bytes] = None,
                 timeout: Optional[float] = None) -> Any:
        headers = {"X-Alarm-Client": "1", "Accept": "application/json"}
        data = None
        if raw is not None:
            data, headers["Content-Type"] = raw, "application/octet-stream"
        elif body is not None or method != "GET":
            data, headers["Content-Type"] = json.dumps(body or {}).encode(), "application/json"
        request = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            try:
                message = json.loads(exc.read() or b"{}").get("error") or exc.reason
            except ValueError:
                message = exc.reason
            raise ApiError(str(message)) from None
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
            raise DaemonDown(f"{NOT_RUNNING} ({exc})") from None
        return json.loads(payload or b"{}")

    def get(self, path: str, **kw: Any) -> Any:
        return self._request("GET", path, **kw)

    def post(self, path: str, body: Optional[dict] = None, **kw: Any) -> Any:
        return self._request("POST", path, body or {}, **kw)

    def put_file(self, path: str, data: bytes, **query: str) -> Any:
        qs = urllib.parse.urlencode({k: v for k, v in query.items() if v})
        return self._request("PUT", f"{path}?{qs}" if qs else path, raw=data, timeout=120)

    # -- conveniences ---------------------------------------------------------------------------

    def health(self, timeout: float = 1.0) -> bool:
        try:
            return bool(self._request("GET", "/api/health", timeout=timeout).get("ok"))
        except (DaemonDown, ApiError, ValueError):
            return False

    def state(self, timeout: Optional[float] = None) -> dict:
        return self.get("/api/state", timeout=timeout)
