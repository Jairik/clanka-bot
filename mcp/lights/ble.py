"""One resident Bleak session per saved controller.

The legacy Go assistant already kept a long-lived ``ble.py`` helper and this
module preserves its proven behaviour: a client stays connected after a write,
a lost link is dropped and reconnected (up to three attempts in all), and idle
clients are released. The
difference is that there is no second process hop: the MCP server and the
Bleak loop live in the same process, so two successive operations reuse one
connection and a reconnect happens in place.

Bleak is imported lazily so the protocol, device and MCP tests do not need a
Bluetooth stack or the dependency installed.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

log = logging.getLogger("lights")
_MAC = re.compile(
    r"(?i)(?<![0-9a-f])(?:(?:[0-9a-f]{2}[:_-]){5}[0-9a-f]{2}"
    r"|(?:[0-9a-f]{2}\.){5}[0-9a-f]{2}"
    r"|(?:[0-9a-f]{4}\.){2}[0-9a-f]{4}"
    r"|[0-9a-f]{12})(?![0-9a-f])"
)


def mask_addresses(text: str) -> str:
    """Replace colon, hyphen, dotted and compact Bluetooth addresses."""
    return _MAC.sub("<addr>", text)


def _reason(exc: BaseException) -> str:
    """One log-safe line: exception type and message with addresses masked."""
    text = mask_addresses(str(exc).strip().splitlines()[-1] if str(exc).strip() else "")
    return f"{type(exc).__name__}: {text}"[:200] if text else type(exc).__name__


def bluez_device_path(adapter: str, address: str) -> str:
    """BlueZ's D-Bus path for a known controller address."""
    return f"{adapter}/dev_{address.upper().replace(':', '_')}"


class _DirectBleakClient:
    """Bleak client that connects to BlueZ's existing device object.

    ``BleakClient(address)`` runs a fresh BleakScanner discovery before every
    connect. On BlueZ that is a 100% duty-cycle active scan, which starves
    A2DP, drops the other LE links, and explains the multi-second connects and
    timeout failures. Passing a BLEDevice with BlueZ's D-Bus path skips it.
    Scanning is only a fallback for a controller BlueZ has not seen yet.
    """

    def __init__(self, address: str, timeout: float = 10) -> None:
        self.address = address
        self._timeout = timeout
        self._client: Optional[object] = None

    async def connect(self) -> None:
        from bleak import BleakClient, BleakScanner
        from bleak.backends.bluezdbus.manager import get_global_bluez_manager
        from bleak.backends.device import BLEDevice
        from bleak.exc import BleakDeviceNotFoundError

        manager = await get_global_bluez_manager()
        adapter = manager.get_default_adapter()
        path = bluez_device_path(adapter, self.address)
        try:
            manager.get_device_address(path)
        except Exception:  # noqa: BLE001 - not in BlueZ yet; resolve once
            device = await BleakScanner.find_device_by_address(
                self.address, timeout=self._timeout
            )
            if device is None:
                raise BleakDeviceNotFoundError(
                    self.address, f"Device with address {self.address} was not found."
                ) from None
        else:
            device = BLEDevice(self.address, None, {"path": path})
        client = BleakClient(device, timeout=self._timeout)
        await client.connect()
        self._client = client

    async def disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.disconnect()

    @property
    def is_connected(self) -> bool:
        client = self._client
        if client is None:
            return False
        try:
            return bool(client.is_connected)
        except Exception:  # noqa: BLE001 - a broken client is not connected
            return False

    @property
    def services(self):
        client = self._client
        return None if client is None else client.services

    async def write_gatt_char(self, characteristic, data, response: bool = False) -> None:
        client = self._client
        if client is None:
            raise OSError("not connected")
        await client.write_gatt_char(characteristic, data, response=response)

    def __getattr__(self, name: str):
        client = self.__dict__.get("_client")
        if client is None:
            raise AttributeError(name)
        return getattr(client, name)


def _default_client(address: str, timeout: float = 10):
    return _DirectBleakClient(address, timeout)


def connected(client) -> bool:
    """Bleak exposes ``is_connected`` as a property; anything else is a no."""
    try:
        return bool(client.is_connected)
    except Exception:
        return False


def wants_response(client, characteristic: str) -> bool:
    """Use an acknowledged write when the characteristic offers one.

    A write without response only proves the packet left the Pi; an ATT
    Write Response shows the controller received it, so a dead link fails
    the write instead of silently dropping the command.
    """
    try:
        char = client.services.get_characteristic(characteristic)
        return char is not None and "write" in char.properties
    except Exception:  # noqa: BLE001 - fakes and unresolved services
        return False


@dataclass
class Session:
    client: object
    used: float = field(default_factory=time.monotonic)
    since: float = field(default_factory=time.monotonic)


class BleSessions:
    """Reuse one connected client per address and recover a lost link in place."""

    def __init__(
        self,
        client_factory: Optional[Callable[..., object]] = None,
        idle_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        attempts: int = 3,
        pace: float = 0.3,
        is_audio_playing: Optional[Callable[[], Awaitable[bool]]] = None,
        backoff_base: float = 3.0,
        backoff_cap: float = 300.0,
        stable_after: float = 60.0,
        flap_cap: float = 30.0,
        reachable_window: float = 600.0,
    ) -> None:
        self._factory = client_factory or _default_client
        # On the Pi a cold connect can still take several seconds during GATT
        # discovery, so keep three attempts inside the service's write budget.
        self._attempts = max(1, attempts)
        self._idle_s = idle_s
        self._clock = clock
        self._sessions: dict[str, Session] = {}
        # One lock per controller: a slow connect or Bleak cleanup on one light
        # must not block a write to another. The registry lock only guards the
        # short lock/session bookkeeping, never an await on a device.
        self._locks: dict[str, asyncio.Lock] = {}
        self._registry = asyncio.Lock()
        self._closing = False
        # ELK firmware drops commands sent back to back; space writes to one
        # controller. Different controllers still run in parallel.
        self._pace = pace
        self._last_write: dict[str, float] = {}
        # A write cancelled mid-flight leaves the link in an unknown state.
        self._suspect: set[str] = set()
        self._failures: dict[str, int] = {}
        self._next_try: dict[str, float] = {}
        # BlueZ makes one LE connection at a time per adapter; a second
        # concurrent connect fails with "Operation already in progress".
        # Every connect takes this lock, and a command preempts a background
        # keepalive connect instead of queueing behind a flaky controller.
        self._adapter = asyncio.Lock()
        self._background: Optional[asyncio.Task] = None
        # Background reconnects yield while Bluetooth audio is playing; on-demand
        # command writes never consult this probe.
        self._is_audio_playing = is_audio_playing
        self._audio_paused = False
        self._audio_error_logged = False
        self._backoff_base = backoff_base
        self._backoff_cap = backoff_cap
        self._stable_after = stable_after
        # A controller that connected recently is reachable, just unstable, so
        # its retries stop at flap_cap instead of the full backoff_cap. One that
        # has not connected within reachable_window backs off all the way.
        self._flap_cap = flap_cap
        self._reachable_window = reachable_window
        self._last_connected: dict[str, float] = {}
        # Alarm prepare holds links warm: connect on demand in the background
        # and skip idle expiry for each address until its deadline.
        self._hold_until: dict[str, float] = {}
        self._hold_tasks: set[asyncio.Task] = set()
        self._hold_connecting: set[str] = set()

    @property
    def sessions(self) -> dict[str, Session]:
        return self._sessions

    async def write(
        self,
        address: str,
        characteristic: str,
        payload: bytes,
        deadline: Optional[float] = None,
        *,
        connect: bool = True,
    ) -> None:
        if not address:
            raise ValueError("missing address")
        if not connect:
            await self._write_without_connect(address, characteristic, payload, deadline)
            return
        if not self.is_connected(address):
            # A background reconnect may hold this controller's lock or the
            # adapter; a command always goes first.
            await self._preempt_background()
        lock = await self._lock_for(address)
        async with lock:
            if self._closing:
                raise OSError("lights: shutting down")
            def remaining() -> float:
                if deadline is None:
                    return 10.0
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("write budget exhausted")
                return min(10.0, left)

            last_error: Optional[BaseException] = None
            for attempt in range(self._attempts):
                last = attempt == self._attempts - 1
                timeout = remaining()
                session = self._sessions.get(address)
                if address in self._suspect:
                    self._suspect.discard(address)
                    await self._drop(address)
                    session = None
                if session is None or not connected(session.client):
                    await self._drop(address)
                    # Cleanup can await Bleak's disconnect reply; re-check the
                    # budget before starting a fresh connect.
                    started = time.monotonic()
                    # Waiting for the adapter is bounded by the whole budget,
                    # not by one connect attempt: a reliable controller queued
                    # behind another's connect must not time out unattempted.
                    await self._preempt_background()
                    budget = 10.0 if deadline is None else deadline - time.monotonic()
                    if budget <= 0:
                        raise TimeoutError("write budget exhausted")
                    try:
                        async with asyncio.timeout(budget):
                            await self._adapter.acquire()
                    except TimeoutError:
                        log.warning("lights: adapter busy for %.1fs", time.monotonic() - started)
                        raise
                    try:
                        # Constructing a Bleak client captures its timeout, so
                        # enforce what is left around the connect itself.
                        client = self._factory(address, timeout=remaining())
                        # The factory can block; re-check before connecting.
                        timeout = remaining()
                        started = time.monotonic()
                        # One connect at a time. Cancelling and awaiting lets
                        # Bleak finish its own cleanup before a retry, so no
                        # abandoned task can disconnect a later session.
                        async with asyncio.timeout(timeout):
                            await client.connect()
                    except TimeoutError as exc:
                        self._failures[address] = self._failures.get(address, 0) + 1
                        log.warning("lights: connect attempt %d exceeded %.1fs", attempt + 1, time.monotonic() - started)
                        # A backend timeout can happen before our budget is
                        # spent; retry only once its cleanup has returned.
                        if not last:
                            try:
                                remaining()
                            except TimeoutError:
                                raise
                            last_error = exc
                            continue
                        raise
                    except asyncio.CancelledError:
                        log.warning("lights: connect attempt %d cancelled after %.1fs", attempt + 1, time.monotonic() - started)
                        raise
                    except Exception as exc:  # noqa: BLE001 - the reason is reported
                        self._failures[address] = self._failures.get(address, 0) + 1
                        log.warning("lights: connect attempt %d failed after %.1fs: %s", attempt + 1, time.monotonic() - started, _reason(exc))
                        last_error = exc
                        if last:
                            raise
                        continue
                    finally:
                        self._adapter.release()
                    log.info("lights: connected on attempt %d in %.1fs", attempt + 1, time.monotonic() - started)
                    now = self._clock()
                    session = Session(client, used=now, since=now)
                    self._sessions[address] = session
                    self._last_connected[address] = now
                session.used = self._clock()
                gap = self._last_write.get(address, 0.0) + self._pace - time.monotonic()
                if gap > 0:
                    await asyncio.sleep(gap)
                remaining()
                try:
                    async with asyncio.timeout(remaining()):
                        await session.client.write_gatt_char(
                            characteristic, payload, response=wants_response(session.client, characteristic)
                        )
                    self._last_write[address] = time.monotonic()
                    self._last_connected[address] = self._clock()
                    self._failures.pop(address, None)
                    self._next_try.pop(address, None)
                    return
                except asyncio.CancelledError:
                    self._suspect.add(address)
                    raise
                except Exception as exc:  # noqa: BLE001 - retried once on a fresh link
                    # Every command is an absolute state (on, off, a colour, a
                    # level or a named mode), so resending one is harmless.
                    # Reconnect and retry within the remaining attempts.
                    log.warning("lights: write failed: %s", _reason(exc))
                    await self._drop(address)
                    last_error = exc
                    if last:
                        raise
                    continue
            if last_error is not None:
                raise last_error
            raise OSError("disconnected")

    async def _write_without_connect(
        self, address: str, characteristic: str, payload: bytes, deadline: Optional[float]
    ) -> None:
        """Write only on a current live session; never connect or retry."""
        def remaining() -> float:
            if deadline is None:
                return 10.0
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("write budget exhausted")
            return min(10.0, left)

        lock = await self._lock_for(address)
        async with lock:
            if self._closing:
                raise OSError("lights: shutting down")
            session = self._sessions.get(address)
            if address in self._suspect:
                self._suspect.discard(address)
                await self._drop(address)
                session = None
            if session is None or not connected(session.client):
                if session is not None:
                    await self._drop(address)
                raise OSError("lights: not connected")
            session.used = self._clock()
            gap = self._last_write.get(address, 0.0) + self._pace - time.monotonic()
            if gap > 0:
                await asyncio.sleep(gap)
            remaining()
            try:
                async with asyncio.timeout(remaining()):
                    await session.client.write_gatt_char(
                        characteristic, payload, response=wants_response(session.client, characteristic)
                    )
            except asyncio.CancelledError:
                self._suspect.add(address)
                raise
            except Exception as exc:  # noqa: BLE001 - reported without reconnecting
                log.warning("lights: write failed: %s", _reason(exc))
                await self._drop(address)
                raise
            self._last_write[address] = time.monotonic()
            self._last_connected[address] = self._clock()
            self._failures.pop(address, None)
            self._next_try.pop(address, None)

    async def _lock_for(self, address: str) -> asyncio.Lock:
        async with self._registry:
            lock = self._locks.get(address)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[address] = lock
            return lock

    async def close(self, address: str) -> None:
        async with await self._lock_for(address):
            await self._drop(address)

    async def close_all(self) -> None:
        async with self._registry:
            self._closing = True
            # Every write takes its address lock before connecting, so this
            # includes a first connect that has no session yet. Waiting on the
            # lock lets the write register or fail, then the drop closes it.
            addresses = list(self._locks)
            hold_tasks = list(self._hold_tasks)
        self._hold_until.clear()
        for task in hold_tasks:
            if not task.done():
                task.cancel()
        for task in hold_tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for address in addresses:
            async with await self._lock_for(address):
                await self._drop(address)

    async def maintain(self, addresses: list[str], interval: float = 1.0, timeout: float = 10.0) -> None:
        """Keep healthy links connected without crowding Bluetooth audio.

        Existing links are never dropped to make room. While the Echo sink is
        RUNNING no background reconnect starts; a command still connects on
        demand. Otherwise a lost or failed controller backs off exponentially
        (3 s doubling) so a flaky one cannot keep the radio busy. The wait tops
        out at 30 s (plus jitter) while the controller has connected in the
        last 10 minutes, and at 5 min once it has not.
        """
        while not self._closing:
            checked_audio: Optional[bool] = None
            for address in addresses:
                if self._closing:
                    return
                session = self._sessions.get(address)
                if session is not None and connected(session.client):
                    # Track reachability while the link is live; a long-lived
                    # link that finally drops was reachable a moment ago.
                    self._last_connected[address] = self._clock()
                    # A link that survives the grace period clears its streak.
                    if self._failures.get(address) and self._clock() - session.since >= self._stable_after:
                        self._failures.pop(address, None)
                        self._next_try.pop(address, None)
                    continue
                if session is not None:
                    lock = await self._lock_for(address)
                    if lock.locked():
                        continue
                    async with lock:
                        if self._closing:
                            return
                        current = self._sessions.get(address)
                        if current is not session:
                            continue
                        if current is not None and connected(current.client):
                            continue
                        if current is not None:
                            lifetime = max(0.0, self._clock() - current.since)
                            fails = (
                                1
                                if lifetime >= self._stable_after
                                else self._failures.get(address, 0) + 1
                            )
                            self._failures[address] = fails
                            delay = self._background_delay(fails, address)
                            self._next_try[address] = time.monotonic() + delay
                            log.info(
                                "lights: keepalive link %s dropped after %.1fs; next try in %.0fs",
                                address[-5:],
                                lifetime,
                                delay,
                            )
                            await self._drop(address)
                    continue
                if time.monotonic() < self._next_try.get(address, 0.0):
                    continue
                lock = await self._lock_for(address)
                if lock.locked():
                    continue
                if self._adapter.locked():
                    continue
                # Probe outside the controller lock so a command never waits
                # for pactl; a command still connects on demand during audio.
                playing = await self.audio_playing()
                checked_audio = playing
                if playing:
                    break
                async with lock:
                    if self._closing:
                        return
                    session = self._sessions.get(address)
                    if session is not None and connected(session.client):
                        continue
                    if session is not None:
                        continue
                    if time.monotonic() < self._next_try.get(address, 0.0):
                        continue
                    if self._adapter.locked():
                        continue
                    await self._drop(address)
                    client = self._factory(address, timeout=timeout)
                    started = time.monotonic()
                    try:
                        async with self._adapter:
                            self._background = asyncio.create_task(self._connect_with_timeout(client, timeout))
                            try:
                                await self._background
                            finally:
                                self._background = None
                    except asyncio.CancelledError:
                        task = asyncio.current_task()
                        if task is not None and task.cancelling():
                            raise
                        # A command preempted this attempt; try again later
                        # without counting it as a controller failure.
                        log.info("lights: keepalive connect %s yielded to a command", address[-5:])
                        self._next_try[address] = time.monotonic() + 2.0
                        break
                    except Exception as exc:  # noqa: BLE001 - retried after backoff
                        fails = self._failures.get(address, 0) + 1
                        self._failures[address] = fails
                        delay = self._background_delay(fails, address)
                        self._next_try[address] = time.monotonic() + delay
                        log.info(
                            "lights: keepalive connect %s failed (%d in a row) after %.1fs: %s; next in %.0fs",
                            address[-5:],
                            fails,
                            time.monotonic() - started,
                            _reason(exc),
                            delay,
                        )
                        # Leave the rest of the controllers for the next sweep
                        # instead of starting another connect back to back.
                        break
                    self._next_try.pop(address, None)
                    self._last_connected[address] = self._clock()
                    log.info("lights: keepalive connected %s in %.1fs", address[-5:], time.monotonic() - started)
                    now = self._clock()
                    self._sessions[address] = Session(client, used=now, since=now)
            if checked_audio is not None:
                if checked_audio and not self._audio_paused:
                    self._audio_paused = True
                    log.info("lights: audio playing; pausing background reconnects")
                elif not checked_audio and self._audio_paused:
                    self._audio_paused = False
                    log.info("lights: audio idle; resuming background reconnects")
            await asyncio.sleep(interval)

    def _background_delay(self, failures: int, address: str) -> float:
        """Exponential backoff for recurring background reconnect failures."""
        exponent = min(max(0, failures - 1), 20)
        cap = self._backoff_cap
        last = self._last_connected.get(address)
        if last is not None and self._clock() - last < self._reachable_window:
            cap = min(cap, self._flap_cap)
        delay = min(cap, self._backoff_base * (2**exponent))
        return delay * random.uniform(0.8, 1.2)

    async def audio_playing(self) -> bool:
        """Whether Bluetooth audio is playing; probe errors fail open as idle."""
        if self._is_audio_playing is None:
            return False
        try:
            playing = bool(await self._is_audio_playing())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never block lights on the probe
            if not self._audio_error_logged:
                self._audio_error_logged = True
                log.warning(
                    "lights: audio state probe failed (%s); continuing keepalive",
                    type(exc).__name__,
                )
            return False
        self._audio_error_logged = False
        return playing

    def failures(self, address: str) -> int:
        """Consecutive failed connects or writes for one controller."""
        return self._failures.get(address, 0)

    def is_connected(self, address: str) -> bool:
        session = self._sessions.get(address)
        return session is not None and connected(session.client)

    @staticmethod
    async def _connect_with_timeout(client, timeout: float) -> None:
        async with asyncio.timeout(timeout):
            await client.connect()

    async def _preempt_background(self) -> None:
        task = self._background
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait([task])

    async def hold(self, addresses: list[str], seconds: float) -> None:
        """Connect addresses on demand in the background and hold off idle expiry.

        Returns at once. The connect path preempts a background keepalive like a
        command does and is allowed while Bluetooth audio is playing.
        """
        if seconds <= 0 or self._closing:
            return
        deadline = self._clock() + seconds
        for address in addresses:
            self._hold_until[address] = deadline
            if self._closing or self.is_connected(address) or address in self._hold_connecting:
                continue
            self._hold_connecting.add(address)
            task = asyncio.create_task(self._connect_for_hold(address))
            self._hold_tasks.add(task)
            task.add_done_callback(self._hold_done)

    def _hold_done(self, task: asyncio.Task) -> None:
        self._hold_tasks.discard(task)
        if not task.cancelled():
            try:
                task.exception()
            except Exception:  # noqa: BLE001 - already logged in _connect_for_hold
                pass

    async def _connect_for_hold(self, address: str, timeout: float = 10.0) -> None:
        try:
            if self._closing or self.is_connected(address):
                return
            await self._preempt_background()
            lock = await self._lock_for(address)
            async with lock:
                if self._closing or self.is_connected(address):
                    return
                await self._drop(address)
                await self._preempt_background()
                started = time.monotonic()
                try:
                    async with asyncio.timeout(timeout):
                        await self._adapter.acquire()
                    try:
                        client = self._factory(address, timeout=timeout)
                        async with asyncio.timeout(timeout):
                            await client.connect()
                    finally:
                        self._adapter.release()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - prepare is best effort
                    self._failures[address] = self._failures.get(address, 0) + 1
                    log.info(
                        "lights: prepare connect %s failed after %.1fs: %s",
                        address[-5:],
                        time.monotonic() - started,
                        _reason(exc),
                    )
                    return
                if self._closing:
                    try:
                        await client.disconnect()
                    except Exception:  # noqa: BLE001 - shutdown cleanup
                        pass
                    return
                now = self._clock()
                self._sessions[address] = Session(client, used=now, since=now)
                self._next_try.pop(address, None)
                self._last_connected[address] = now
                log.info(
                    "lights: prepare connected %s in %.1fs",
                    address[-5:],
                    time.monotonic() - started,
                )
        finally:
            self._hold_connecting.discard(address)

    async def expire(self) -> None:
        """Drop sessions idle past the limit. A missing clock tick is harmless."""
        if self._idle_s <= 0:
            return
        now = self._clock()
        for address, until in list(self._hold_until.items()):
            if until <= now:
                self._hold_until.pop(address, None)
        cutoff = now - self._idle_s
        held = set(self._hold_until)
        async with self._registry:
            rows = list(self._sessions.items())
        for address, session in rows:
            if address in held or session.used > cutoff:
                continue
            async with await self._lock_for(address):
                current = self._sessions.get(address)
                if self._hold_until.get(address, float("-inf")) > self._clock():
                    continue
                if current is not None and current.used <= cutoff:
                    await self._drop(address)

    async def run_idle_expiry(self, interval: float = 1.0) -> None:
        while True:
            await asyncio.sleep(interval)
            await self.expire()

    async def _drop(self, address: str) -> None:
        session = self._sessions.get(address)
        if session is None:
            return
        if connected(session.client):
            try:
                await session.client.disconnect()
            except asyncio.CancelledError:
                # Leave the registry entry in place. Shutdown's close_all still
                # sees the live client and disconnects it; popping first would
                # leak an open link that no later drop can find.
                raise
            except Exception:  # noqa: BLE001 - a dead link is already gone
                pass
        # Remove only after the disconnect attempt: a cancelled idle expiry
        # must not drop a live client from the registry.
        self._sessions.pop(address, None)
