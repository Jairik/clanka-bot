"""Alarm lighting: the desired-state reconciler and fail-open client for the lights service.

``alarmd`` decides *when* (which alarm is ringing, snoozed, or inside its sunrise window) and the lights
service decides *how* (BLE writes, audio priority, presets). A single background worker performs every
HTTP call, so nothing here runs under the daemon lock or delays a ring. Failures are swallowed, recorded
in ``LightsClient.status`` and logged at most once a minute.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

from . import settings as settings_mod

log = logging.getLogger("alarm.lights")

TEST_OWNER = "alarm-test"
TEST_SECONDS = 10.0
REASSERT_SECONDS = 30.0
SCENES_SECONDS = 60.0
RETRY_SECONDS = 5.0
TOKEN_RETRY_SECONDS = 1.0
MIN_LOG_INTERVAL = 60.0
DEFAULT_MODES = ["rainbow", "pulse", "strobe"]

_PRESET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_HEX = re.compile(r"#[0-9a-fA-F]{6}")


def validate_scene(value: Any) -> str:
    """A ring/test scene: ``pulse``, ``rainbow``, ``strobe``, ``#rrggbb`` or ``preset:<name>``."""
    text = str(value).strip()
    low = text.lower()
    if low == "none":
        return "none"
    if low in ("pulse", "rainbow", "strobe"):
        return low
    if _HEX.fullmatch(text):
        return low
    if text.startswith("preset:") and _PRESET_NAME.fullmatch(text[7:]):
        return "preset:" + text[7:]
    raise ValueError("lights must be none, pulse, rainbow, strobe, #rrggbb or preset:<name>")


def validate_scene_or_empty(value: Any) -> str:
    text = str(value).strip()
    if not text:
        return ""
    return validate_scene(text)


def validate_after(value: Any) -> str:
    text = str(value).strip()
    if text in ("", "baseline", "keep"):
        return text
    if text.startswith("preset:") and _PRESET_NAME.fullmatch(text[7:]):
        return text
    raise ValueError("lights_after must be empty, baseline, keep or preset:<name>")


def clean_alarm_lights(value: Any) -> Optional[str]:
    """Normalise an alarm's own ``lights`` field: None/"" = the settings default, else a scene."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return validate_scene(text)


def ring_scene(alarm: Any, cfg: dict[str, Any]) -> Optional[str]:
    """The scene a ringing alarm should show, or None when it has no lights."""
    raw = getattr(alarm, "lights", None)
    if raw is None:
        key = "alarm_lights" if getattr(alarm, "kind", "alarm") == "alarm" else "timer_lights"
        raw = cfg.get(key, "")
    raw = str(raw or "").strip()
    if not raw or raw.lower() == "none":
        return None
    return raw


def sunrise_for(alarm: Any, cfg: dict[str, Any]) -> int:
    """Effective sunrise minutes: clock alarms only; None on the alarm means the setting."""
    if getattr(alarm, "kind", "timer") != "alarm":
        return 0
    raw = getattr(alarm, "sunrise_minutes", None)
    if raw is None:
        raw = cfg.get("sunrise_minutes", 0)
    try:
        return max(0, min(120, int(raw or 0)))
    except (TypeError, ValueError):
        return 0


def owner_for(alarm: Any) -> str:
    ident = alarm if isinstance(alarm, str) else alarm.id
    return f"alarm-{ident}"


def desired_for(alarm: Any, cfg: dict[str, Any], now: float) -> Optional[dict[str, Any]]:
    """The one effect this alarm wants right now, or None."""
    state = getattr(alarm, "state", "pending")
    if state == "ringing":
        scene = ring_scene(alarm, cfg)
        if scene:
            return {"kind": "scene", "scene": scene}
        if sunrise_for(alarm, cfg) > 0:
            return {"kind": "scene", "scene": "sunrise-end"}
        return None
    if not getattr(alarm, "enabled", True):
        return None
    if state == "snoozed":
        if sunrise_for(alarm, cfg) > 0:
            return {"kind": "scene", "scene": "sunrise-end"}
        return None
    if state == "pending":
        sun = sunrise_for(alarm, cfg)
        if sun > 0:
            occurrence = getattr(alarm, "occurrence", 0.0) or getattr(alarm, "due", 0.0)
            start = occurrence - sun * 60
            if start <= now < getattr(alarm, "due", occurrence):
                return {"kind": "sunrise", "start": start, "end": occurrence}
    return None


def desired_effects(alarms: Any, cfg: dict[str, Any], now: float) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for alarm in alarms:
        spec = desired_for(alarm, cfg, now)
        if spec is not None:
            out[owner_for(alarm)] = spec
    return out


def preconnect_seconds_for(alarm: Any, cfg: dict[str, Any], now: float) -> Optional[int]:
    """POST /v1/prepare body seconds once the pre-connect instant is reached, else None."""
    pre = int(cfg.get("lights_preconnect_seconds") or 0)
    if pre <= 0:
        return None
    if not getattr(alarm, "enabled", True):
        return None
    if getattr(alarm, "state", "pending") not in ("pending", "snoozed"):
        return None
    if ring_scene(alarm, cfg) is None and sunrise_for(alarm, cfg) <= 0:
        return None
    if getattr(alarm, "due", 0) - pre > now:
        return None
    return max(1, min(600, pre + 60))


def sunrise_start_for(alarm: Any, cfg: dict[str, Any]) -> Optional[float]:
    """When an enabled pending alarm's sunrise ramp starts, if it has one."""
    if not getattr(alarm, "enabled", True) or getattr(alarm, "state", "pending") != "pending":
        return None
    sun = sunrise_for(alarm, cfg)
    if sun <= 0:
        return None
    occurrence = getattr(alarm, "occurrence", 0.0) or getattr(alarm, "due", 0.0)
    return occurrence - sun * 60


SUNRISE_END = {"kind": "scene", "scene": "sunrise-end"}


def restore_for(cfg: dict[str, Any], had_sunrise: bool) -> str:
    """What a dismissal leaves behind. Auto: a sunrise alarm settles on the sunrise's warm white
    (not a pulsing ring scene), any other alarm restores the lights as they were."""
    choice = str(cfg.get("lights_after") or "").strip()
    if not choice:
        return "sunrise-end" if had_sunrise else "baseline"
    return choice


class LightsClient:
    """Tiny JSON client for the lights effects API. Every failure is caught and recorded, never raised."""

    def __init__(self, base_url: Any, token: Any = "", *, timeout: float = 3.0,
                 clock: Optional[Callable[[], float]] = None):
        self._url = base_url
        self._token = token
        self.timeout = timeout
        self._clock = clock or (lambda: time.time())
        self.status: dict[str, Any] = {"ok": False, "error": None, "at": None}
        self.last_http_status: Optional[int] = None
        self._lock = threading.Lock()
        self._last_log: Optional[float] = None

    def _resolve(self, value: Any) -> str:
        return str((value() if callable(value) else value) or "").strip()

    def _set_status(self, ok: bool, error: Optional[str], error_token: str = "") -> None:
        now = float(self._clock())
        if error and error_token:
            error = error.replace(error_token, "***")
        with self._lock:
            self.status = {"ok": ok, "error": error, "at": now}
            should_log = bool(error) and (self._last_log is None or now - self._last_log >= MIN_LOG_INTERVAL)
            if should_log:
                self._last_log = now
        if should_log:
            log.warning("lights: %s", error)

    def note_error(self, message: str) -> None:
        """Record a client-side failure (for example no token configured) without making a request."""
        self._set_status(False, str(message))

    def set_disabled(self) -> None:
        now = float(self._clock())
        with self._lock:
            self.status = {"ok": False, "error": None, "at": now}

    def _request(self, method: str, path: str, body: Any = None) -> Optional[dict[str, Any]]:
        token = ""
        self.last_http_status = None
        try:
            url = self._resolve(self._url).rstrip("/")
            token = self._resolve(self._token)
            if not url:
                self._set_status(False, "lights_url is not set", token)
                return None
            if not token:
                self._set_status(False, "no lights token", "")
                return None
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            request = urllib.request.Request(url + path, data=data, method=method, headers=headers)
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
            payload = json.loads(raw or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("unexpected lights response")
            self._set_status(True, None)
            return payload
        except urllib.error.HTTPError as exc:
            self.last_http_status = exc.code
            detail = ""
            try:
                raw = exc.read()
                parsed = json.loads(raw or b"{}")
                if isinstance(parsed, dict) and parsed.get("error"):
                    detail = f": {parsed['error']}"
            except Exception:  # noqa: BLE001 - an unreadable error body is still an error
                pass
            self._set_status(False, f"HTTP {exc.code}{detail}", token)
            return None
        except Exception as exc:  # noqa: BLE001 - fail open: lights never break an alarm
            self._set_status(False, str(exc) or type(exc).__name__, token)
            return None

    def get_effects(self) -> Optional[dict[str, Any]]:
        return self._request("GET", "/v1/effects")

    def put_effect(self, owner: str, spec: dict[str, Any]) -> Optional[dict[str, Any]]:
        path = "/v1/effects/" + urllib.parse.quote(owner, safe="")
        return self._request("PUT", path, spec)

    def delete_effect(self, owner: str, restore: str = "baseline") -> Optional[dict[str, Any]]:
        path = "/v1/effects/" + urllib.parse.quote(owner, safe="")
        if restore:
            path += "?restore=" + urllib.parse.quote(str(restore), safe=":")
        return self._request("DELETE", path)

    def prepare(self, seconds: int) -> Optional[dict[str, Any]]:
        try:
            seconds = max(1, min(600, int(seconds)))
        except (TypeError, ValueError):
            self._set_status(False, "bad prepare seconds")
            return None
        return self._request("POST", "/v1/prepare", {"seconds": seconds})


class LightsWorker:
    """One background thread reconciling the daemon's desired effects with the lights service."""

    def __init__(self, settings: Callable[[], dict[str, Any]], *,
                 clock: Optional[Callable[[], float]] = None,
                 client: Optional[LightsClient] = None, start: bool = True):
        self.settings = settings
        self.clock = clock or (lambda: time.time())
        self.client = client or LightsClient(
            lambda: self.settings().get("lights_url") or "",
            lambda: self._read_token(),
            clock=self.clock,
        )
        self._test_seconds: Optional[float] = None
        self._cond = threading.Condition()
        self._state_lock = threading.Lock()
        self._desired: dict[str, dict[str, Any]] = {}
        self._have_desired = False
        self._restores: dict[str, str] = {}
        self._prepares: list[tuple[int, float]] = []   # (seconds, give up at)
        self._test_scene: Optional[str] = None
        self._test_until: Optional[float] = None
        self._wake = False
        self._stop = False
        self._thread: Optional[threading.Thread] = None
        # Worker-thread-only bookkeeping.
        self._last: dict[str, dict[str, Any]] = {}
        self._last_put: dict[str, float] = {}
        self._last_attempt: dict[str, float] = {}
        self._pending_restore: dict[str, str] = {}
        self._need_discovery = True
        self._discovery_attempt: Optional[float] = None
        self._token_missing = False
        self._scenes: dict[str, list[str]] = {"presets": [], "modes": list(DEFAULT_MODES)}
        self._scenes_at: Optional[float] = None
        if start:
            self.start()

    # -- configuration helpers -------------------------------------------------------------------

    @property
    def test_seconds(self) -> float:
        return TEST_SECONDS if self._test_seconds is None else self._test_seconds

    @test_seconds.setter
    def test_seconds(self, value: float) -> None:
        self._test_seconds = float(value)

    def _read_token(self, cfg: Optional[dict[str, Any]] = None) -> str:
        cfg = cfg if cfg is not None else self.settings()
        name = str(cfg.get("lights_token_env") or "LIGHTS_MCP_TOKEN").strip() or "LIGHTS_MCP_TOKEN"
        try:
            env = settings_mod.read_env_file(settings_mod.hermes_home() / ".env")
        except Exception:  # noqa: BLE001 - a broken env file just means no token
            env = {}
        if name in env:
            value = env.get(name, "")
        else:
            value = os.environ.get(name, "")
        return str(value or "").strip()

    def has_token(self) -> bool:
        return bool(self._read_token())

    @property
    def status(self) -> dict[str, Any]:
        return dict(self.client.status)

    def scenes(self) -> dict[str, list[str]]:
        with self._state_lock:
            return {"presets": list(self._scenes["presets"]), "modes": list(self._scenes["modes"])}

    def _update_scenes(self, payload: dict[str, Any], now: float) -> None:
        with self._state_lock:
            presets = payload.get("presets")
            modes = payload.get("modes")
            if isinstance(presets, list):
                self._scenes["presets"] = [str(p) for p in presets if isinstance(p, str)]
            if isinstance(modes, list):
                self._scenes["modes"] = [str(m) for m in modes if isinstance(m, str)]
            self._scenes_at = now

    # -- thread and queue ------------------------------------------------------------------------

    def start(self) -> None:
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(target=self._run, name="alarm-lights", daemon=True)
            self._thread.start()

    def shutdown(self) -> None:
        with self._cond:
            self._stop = True
            self._wake = True
            self._cond.notify_all()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)

    def update(self, desired: dict[str, dict[str, Any]], restores: Optional[dict[str, str]] = None) -> None:
        """Hand the daemon's complete desired state to the worker. Never blocks on HTTP."""
        clean = {str(owner): dict(spec) for owner, spec in (desired or {}).items()}
        with self._cond:
            self._desired = clean
            self._restores = {str(k): str(v) for k, v in (restores or {}).items() if str(k) not in clean}
            for owner in list(self._pending_restore):
                if owner in clean:
                    self._pending_restore.pop(owner, None)
            self._have_desired = True
            self._wake = True
            self._cond.notify_all()

    def prepare(self, seconds: int) -> None:
        with self._cond:
            # Retried until it succeeds or the pre-connect window is over.
            self._prepares.append((int(seconds), float(self.clock()) + max(1, int(seconds) - 60)))
            self._wake = True
            self._cond.notify_all()

    def test_scene(self, scene: str) -> None:
        with self._cond:
            self._test_scene = scene
            self._test_until = float(self.clock()) + float(self.test_seconds)
            self._wake = True
            self._cond.notify_all()

    def _timeout_locked(self) -> Optional[float]:
        if not self._have_desired:
            return None
        now = float(self.clock())
        deadlines: list[float] = []
        for owner, spec in self._desired.items():
            prev = self._last.get(owner)
            attempt = self._last_attempt.get(owner)
            if prev != spec:
                deadlines.append(attempt + RETRY_SECONDS if attempt is not None else now)
            elif attempt is not None:
                deadlines.append(attempt + RETRY_SECONDS)
            else:
                put_at = self._last_put.get(owner, now)
                deadlines.append(put_at + REASSERT_SECONDS)
        for owner in self._last:
            if owner in self._desired:
                continue
            attempt = self._last_attempt.get(owner)
            deadlines.append(attempt + RETRY_SECONDS if attempt is not None else now)
        if self._test_scene is not None and self._test_until is not None:
            deadlines.append(self._test_until)
        if self._prepares:
            deadlines.append(now + RETRY_SECONDS)
        if self._token_missing:
            deadlines.append((self._discovery_attempt if self._discovery_attempt is not None else now)
                             + TOKEN_RETRY_SECONDS)
        if self._need_discovery or self._scenes_at is None:
            if self._discovery_attempt is not None:
                deadlines.append(self._discovery_attempt + RETRY_SECONDS)
            else:
                deadlines.append(now)
        else:
            refresh = self._scenes_at + SCENES_SECONDS
            if self._discovery_attempt is not None:
                refresh = max(refresh, self._discovery_attempt + RETRY_SECONDS)
            deadlines.append(refresh)
        wait = (min(deadlines) - now) if deadlines else RETRY_SECONDS
        return max(0.01, min(wait, 300.0))

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stop and not self._wake:
                    timeout = self._timeout_locked()
                    self._cond.wait(timeout)
                if self._stop:
                    return
                self._wake = False
            try:
                self._pass()
            except Exception:  # noqa: BLE001 - the lights worker must never die
                log.exception("lights worker pass failed")

    # -- reconciliation --------------------------------------------------------------------------

    def _pass(self) -> None:
        cfg = self.settings()
        now = float(self.clock())
        with self._cond:
            if self._test_scene is not None and self._test_until is not None and now >= self._test_until:
                self._test_scene = None
                self._test_until = None
            desired = {owner: dict(spec) for owner, spec in self._desired.items()}
            if self._test_scene is not None:
                desired[TEST_OWNER] = {"kind": "scene", "scene": self._test_scene}
            restores = dict(self._restores)
            self._prepares = [(sec, until) for sec, until in self._prepares if until > now]
            prepares = list(self._prepares)

        enabled = bool(cfg.get("lights_enabled", True))
        token = self._read_token(cfg)
        env_name = str(cfg.get("lights_token_env") or "LIGHTS_MCP_TOKEN").strip() or "LIGHTS_MCP_TOKEN"

        if not token:
            self._token_missing = True
            self.client.note_error(f"no lights token ({env_name} is not set)")
            self._discovery_attempt = now
            for owner in set(desired) | {o for o in self._last if o not in desired}:
                if self._last.get(owner) != desired.get(owner):
                    self._last_attempt[owner] = now
            return

        self._token_missing = False
        if not enabled:
            if self._need_discovery:
                # A daemon restarted with lights off still lets go of effects a previous run left.
                payload = self.client.get_effects()
                if isinstance(payload, dict):
                    self._need_discovery = False
                    for effect in payload.get("effects") or []:
                        owner = effect.get("owner") if isinstance(effect, dict) else None
                        if isinstance(owner, str) and owner.startswith("alarm-") and owner not in self._last:
                            self.client.delete_effect(owner, "baseline")
            self.client.set_disabled()
            with self._cond:
                self._test_scene = None
                self._test_until = None
            self._discovery_attempt = now
            for owner in list(self._last):
                result = self.client.delete_effect(owner, "baseline")
                if result is not None:
                    self._last.pop(owner, None)
                    self._last_put.pop(owner, None)
                    self._pending_restore.pop(owner, None)
                    self._last_attempt.pop(owner, None)
                else:
                    self._last_attempt[owner] = now
            for owner, spec in desired.items():
                if owner not in self._last:
                    self._last_attempt[owner] = now
            return

        # Discovery (startup cleanup + preset/mode cache) and periodic scene refresh.
        if self._need_discovery or self._scenes_at is None or now - self._scenes_at >= SCENES_SECONDS:
            payload = self.client.get_effects()
            if isinstance(payload, dict):
                self._discovery_attempt = None
                self._need_discovery = False
                effects = payload.get("effects")
                if isinstance(effects, list):
                    for effect in effects:
                        if not isinstance(effect, dict):
                            continue
                        owner = effect.get("owner")
                        if (isinstance(owner, str) and owner.startswith("alarm-")
                                and owner not in desired and owner not in self._last
                                and owner not in self._pending_restore):
                            # An alarm deleted while the daemon was down: restore the baseline.
                            self.client.delete_effect(owner, "baseline")
                self._update_scenes(payload, now)
            else:
                self._discovery_attempt = now

        # Owners we no longer want: DELETE with the recorded restore reason.
        for owner in list(self._last):
            if owner in desired:
                self._pending_restore.pop(owner, None)
                continue
            self._pending_restore[owner] = restores.get(owner) or "baseline"
        for owner in list(self._pending_restore):
            if owner not in self._last:
                self._pending_restore.pop(owner, None)
        for owner in list(self._last):
            if owner in desired:
                continue
            restore = self._pending_restore.get(owner, "baseline")
            if restore == "sunrise-end":
                # Settle on warm white first (the ring scene may be a pulse), then let go of it.
                if self._last.get(owner) != SUNRISE_END:
                    if self.client.put_effect(owner, dict(SUNRISE_END)) is None:
                        self._last_attempt[owner] = now
                        continue
                    self._last[owner] = dict(SUNRISE_END)
                restore = "keep"
            result = self.client.delete_effect(owner, restore)
            if result is None and self.client.last_http_status == 400 and restore != "baseline":
                # A permanent rejection (a restore preset that no longer exists) must not leave
                # the ring scene up forever: restore the baseline instead.
                result = self.client.delete_effect(owner, "baseline")
            if result is not None or self.client.last_http_status == 400:
                self._last.pop(owner, None)
                self._last_put.pop(owner, None)
                self._pending_restore.pop(owner, None)
                self._last_attempt.pop(owner, None)
            else:
                self._last_attempt[owner] = now

        for item in prepares:
            if self.client.prepare(item[0]) is not None:
                with self._cond:
                    if item in self._prepares:
                        self._prepares.remove(item)

        # New, changed or due-for-reassert desired effects.
        for owner, spec in desired.items():
            prev = self._last.get(owner)
            if prev == spec:
                put_at = self._last_put.get(owner)
                if put_at is not None and now - put_at < REASSERT_SECONDS:
                    self._last_attempt.pop(owner, None)
                    continue
            result = self.client.put_effect(owner, spec)
            if result is not None:
                self._last[owner] = dict(spec)
                self._last_put[owner] = now
                self._last_attempt.pop(owner, None)
                self._pending_restore.pop(owner, None)
            else:
                self._last_attempt[owner] = now
