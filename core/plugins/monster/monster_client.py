"""Stdlib transport for Monster Smart Lighting through the Ayla cloud.

The Monster app exchanges the owner's account for three tokens in a chain:
Copilot login -> partner ticket -> Ayla session. This module owns that chain,
the in-memory session cache with its failure backoff, and the three Ayla calls
the tools need (devices, properties, datapoint writes).

Endpoint and payload shapes follow the MIT-licensed
https://github.com/Aareon/monster-rgbic-ha integration. Nothing here logs,
returns or embeds the owner's email, password or any token in an error.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# Public identifiers of the Monster mobile application. They are the same for
# every install of the app and are not the owner's credentials.
APPLICATION_ID = "MONSTERGEN2"
PARTNER_ID = "162fa71e-46d6-4cc6-9eab-db1925fdcb30"
AYLA_APP_ID = "RGBIC-yQ-id"
AYLA_APP_SECRET = "RGBIC-O7v7HvMh9OjQBz8eA6tL6Pprp8U"

REQUEST_TIMEOUT = 20.0
MAX_BODY = 1 << 20
CREDENTIAL_BACKOFF = 5 * 60.0
TRANSIENT_BACKOFF = 30.0


class MonsterError(RuntimeError):
    """Base class for every Monster failure shown to the tools."""


class MonsterNotConfigured(MonsterError):
    """The profile has no Monster account email and password."""


class MonsterCredentialsError(MonsterError):
    """Monster rejected the account email or password."""


class MonsterNotFound(MonsterError):
    """The cloud does not know the requested device."""


class MonsterUpstreamError(MonsterError):
    """Monster did not answer, or answered with an unusable body."""


class MonsterAPIError(MonsterUpstreamError):
    """A non-authentication HTTP failure; only the status is retained."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


class MonsterValidationError(MonsterError):
    """A user-supplied value was not one the lights accept."""


@dataclass(frozen=True)
class MonsterURLs:
    copilot: str
    sphere: str
    ayla_user: str
    ayla_ads: str

    @classmethod
    def production(cls) -> MonsterURLs:
        return cls(
            copilot="https://api.monstergen2.bycopilot.com",
            sphere="https://sphere.bycopilot.com",
            ayla_user="https://user-field.aylanetworks.com",
            ayla_ads="https://ads-field.aylanetworks.com",
        )


@dataclass(frozen=True)
class Device:
    dsn: str
    name: str
    model: str


def credential_key(email: str, password: str) -> str:
    """Identify an account without keeping the password in the cache."""
    digest = hashlib.sha256(password.encode("utf-8")).hexdigest()[:16]
    return f"{email}\x00{digest}"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never forward an authorization header to a redirect destination.
    def redirect_request(self, *args, **kwargs):
        return None


class MonsterClient:
    """One authenticated client with a cached Ayla session.

    ``now`` is injectable so tests can exercise expiry and backoff without
    sleeping. One sign-in runs at a time; callers that arrive while it is in
    flight wait for its result instead of starting a second login.
    """

    def __init__(
        self,
        urls: MonsterURLs | None = None,
        *,
        timeout: float = REQUEST_TIMEOUT,
        now: Callable[[], float] | None = None,
        device_id: str | None = None,
        max_body: int = MAX_BODY,
    ) -> None:
        self.urls = urls or MonsterURLs.production()
        self._http = urllib.request.build_opener(NoRedirect)
        self.timeout = timeout
        self.max_body = max_body
        self._now = now or time.monotonic
        # A stable install id for this process, as the app sends.
        self._device_id = device_id or str(uuid.uuid4())
        self._lock = threading.Lock()
        self._login_lock = threading.Lock()
        self._token = ""
        self._token_key = ""
        self._token_expires = 0.0
        self._failure_key = ""
        self._failure_until = 0.0
        self._failure_error: MonsterError | None = None

    # -- session -----------------------------------------------------------

    def ensure_token(self, email: str, password: str) -> str:
        key = credential_key(email, password)
        token = self._cached_token(key)
        if token:
            return token

        with self._login_lock:
            # Another caller may have completed the sign-in while we waited.
            token = self._cached_token(key)
            if token:
                return token
            try:
                token, expires = self._login(email, password)
            except MonsterError as exc:
                backoff = (
                    CREDENTIAL_BACKOFF
                    if isinstance(exc, MonsterCredentialsError)
                    else TRANSIENT_BACKOFF
                )
                with self._lock:
                    self._failure_key = key
                    self._failure_until = self._now() + backoff
                    self._failure_error = exc
                raise
            with self._lock:
                self._token = token
                self._token_key = key
                self._token_expires = expires
                self._failure_key = ""
                self._failure_until = 0.0
                self._failure_error = None
            return token

    def _cached_token(self, key: str) -> str:
        with self._lock:
            if self._token and self._token_key == key and self._now() < self._token_expires:
                return self._token
            if (
                self._failure_error is not None
                and self._failure_key == key
                and self._now() < self._failure_until
            ):
                raise self._failure_error
        return ""

    def invalidate(self, key: str) -> None:
        with self._lock:
            if self._token_key == key:
                self._token = ""
                self._token_expires = 0.0

    # -- Ayla calls --------------------------------------------------------

    def devices(self, email: str, password: str) -> list[Device]:
        raw = self._ayla_json(email, password, "GET", "/apiv1/devices.json")
        payload = _decode(raw)
        if not isinstance(payload, list):
            raise MonsterUpstreamError("Monster did not answer with a device list.")
        out: list[Device] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            device = item.get("device")
            if not isinstance(device, dict):
                continue
            dsn = _text(device.get("dsn"))
            if not dsn:
                continue
            name = _text(device.get("product_name")) or _text(device.get("oem_model")) or dsn
            out.append(Device(dsn=dsn, name=name, model=_text(device.get("oem_model"))))
        return out

    def properties(self, email: str, password: str, dsn: str) -> dict[str, Any]:
        path = f"/apiv1/dsns/{_quote(dsn)}/properties.json"
        payload = _decode(self._ayla_json(email, password, "GET", path))
        if not isinstance(payload, list):
            raise MonsterUpstreamError("Monster did not answer with device properties.")
        props: dict[str, Any] = {}
        for item in payload:
            if not isinstance(item, dict):
                continue
            prop = item.get("property")
            if not isinstance(prop, dict):
                continue
            name = _text(prop.get("name"))
            if name:
                props[name] = prop.get("value")
        return props

    def set_property(self, email: str, password: str, dsn: str, name: str, value: Any) -> None:
        path = (
            f"/apiv1/dsns/{_quote(dsn)}/properties/{_quote(name)}/datapoints.json"
        )
        self._ayla_json(
            email, password, "POST", path, body={"datapoint": {"value": value}}
        )

    def _ayla_json(
        self,
        email: str,
        password: str,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> bytes:
        key = credential_key(email, password)
        for attempt in range(2):
            token = self.ensure_token(email, password)
            status, raw = self._request(
                method,
                self.urls.ayla_ads.rstrip("/") + path,
                body=body,
                headers={"Authorization": f"auth_token {token}"},
            )
            if status == 401 and attempt == 0:
                # The session expired early: drop it and retry with a new login.
                self.invalidate(key)
                continue
            if status in (401, 403):
                self.invalidate(key)
                raise MonsterCredentialsError("Monster rejected the account session.")
            if status == 404:
                raise MonsterNotFound("Monster device not found.")
            if not 200 <= status < 300:
                raise MonsterAPIError(status)
            return raw
        raise MonsterCredentialsError("Monster rejected the account session.")

    # -- sign-in chain -----------------------------------------------------

    def _login(self, email: str, password: str) -> tuple[str, float]:
        login_body = {
            "authenticationDetails": {
                "applicationId": APPLICATION_ID,
                "email": email,
                "password": password,
            },
            "deviceDetails": {
                "applicationVersion": "1.0.0",
                "deviceId": self._device_id,
                "deviceModel": "HomeAssistant",
                "deviceType": "phone",
                "osType": "android",
                "osVersion": "1",
                "timezone": {
                    "currentTimeMillis": 0,
                    "offsetMillis": 0,
                    "timezoneId": "UTC",
                },
            },
        }
        status, raw = self._request(
            "POST", self.urls.copilot.rstrip("/") + "/v4/auth/login", body=login_body
        )
        if status in (400, 401, 403):
            raise MonsterCredentialsError("Monster rejected the email or password.")
        if not 200 <= status < 300:
            raise MonsterAPIError(status)
        copilot = _auth_object(raw)
        copilot_token = _text(copilot.get("accessToken")) or _text(
            copilot.get("access_token")
        )
        if not copilot_token:
            raise MonsterCredentialsError("Monster login returned no token.")

        status, raw = self._request(
            "POST",
            self.urls.sphere.rstrip("/")
            + f"/v2/partner/{PARTNER_ID}/acquire_ticket",
            body={"applicationId": APPLICATION_ID},
            headers={"Authorization": f"Bearer {copilot_token}"},
        )
        if not 200 <= status < 300:
            raise MonsterAPIError(status)
        ticket = _text(_auth_object(raw).get("partnerTicket"))
        if not ticket:
            raise MonsterUpstreamError("Monster did not return a partner ticket.")

        status, raw = self._request(
            "POST",
            self.urls.ayla_user.rstrip("/") + "/api/v1/token_sign_in",
            body={"token": ticket, "app_id": AYLA_APP_ID, "app_secret": AYLA_APP_SECRET},
        )
        if not 200 <= status < 300:
            raise MonsterAPIError(status)
        session = _auth_object(raw)
        access_token = _text(session.get("access_token"))
        if not access_token:
            raise MonsterCredentialsError("Monster session returned no token.")
        ttl = _number(session.get("expires_in"))
        if ttl <= 0:
            ttl = 24 * 60 * 60
        # Refresh early so a read cannot race the expiry; very short sessions
        # refresh at half their lifetime.
        lifetime = float(ttl)
        expires_in = lifetime - 300.0 if lifetime > 600.0 else lifetime / 2.0
        return access_token, self._now() + max(expires_in, 1.0)

    # -- HTTP --------------------------------------------------------------

    def _request(
        self,
        method: str,
        url: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        request_headers = {"Accept": "application/json"}
        if payload is not None:
            request_headers["Content-Type"] = "application/json"
        request_headers.update(headers or {})
        request = urllib.request.Request(
            url, data=payload, headers=request_headers, method=method
        )
        try:
            with self._http.open(request, timeout=self.timeout) as response:
                return response.status, response.read(self.max_body)
        except urllib.error.HTTPError as exc:
            # Read and drop the body: it may echo a token into a view.
            try:
                exc.read(self.max_body)
            except OSError:
                pass
            finally:
                exc.close()
            return exc.code, b""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MonsterUpstreamError("Monster did not answer.") from exc


def _auth_object(raw: bytes) -> dict:
    # All three sign-in responses must be JSON objects.
    payload = _decode(raw)
    if not isinstance(payload, dict):
        raise MonsterUpstreamError("Invalid Monster sign-in response.")
    return payload


def _decode(raw: bytes) -> Any:
    # Empty responses are transient protocol failures, including during login.
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise MonsterUpstreamError("Monster answered with an unreadable body.") from exc


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(str(value), safe="")
