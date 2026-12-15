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
from typing import Callable, Optional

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


def _default_client(address: str, timeout: float = 10):
    from bleak import BleakClient  # imported only on a real BLE write

    return BleakClient(address, timeout=timeout)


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


class BleSessions:
    """Reuse one connected client per address and recover a lost link in place."""

    def __init__(
        self,
        client_factory: Optional[Callable[..., object]] = None,
        idle_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        attempts: int = 3,
        pace: float = 0.3,
    ) -> None:
        self._factory = client_factory or _default_client
        # On the Pi about half of the connects to these controllers drop during
        # service discovery within 2-5 s, so two attempts left one write in four
        # unanswered. A third attempt still fits the service's write budget,
        # which bounds the slow case where BlueZ keeps aborting the link.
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

    @property
    def sessions(self) -> dict[str, Session]:
        return self._sessions

    async def write(
        self, address: str, characteristic: str, payload: bytes, deadline: Optional[float] = None
    ) -> None:
        if not address:
            raise ValueError("missing address")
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
                    session = Session(client, used=self._clock())
                    self._sessions[address] = session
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
                    self._failures.pop(address, None)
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
        for address in addresses:
            async with await self._lock_for(address):
                await self._drop(address)

    async def maintain(self, addresses: list[str], interval: float = 1.0, timeout: float = 10.0) -> None:
        """Keep every saved controller connected (``idle_s <= 0``).

        Some controllers only accept a fraction of connects, so paying for one
        on every command loses most commands. A disconnected controller is
        retried with jittered backoff (1, 2, 4, 8, 16 s, then every 60 s), and a
        controller a write is already using is skipped, so a command usually
        finds an open link.
        """
        while not self._closing:
            for address in addresses:
                session = self._sessions.get(address)
                if session is not None and connected(session.client):
                    continue
                if time.monotonic() < self._next_try.get(address, 0.0):
                    continue
                lock = await self._lock_for(address)
                if lock.locked():
                    continue
                async with lock:
                    if self._closing:
                        return
                    session = self._sessions.get(address)
                    if session is not None and connected(session.client):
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
                        continue
                    except Exception as exc:  # noqa: BLE001 - retried after backoff
                        fails = self._failures.get(address, 0) + 1
                        self._failures[address] = fails
                        # A controller that keeps failing backs off to 60 s so
                        # its connect attempts do not crowd the shared radio.
                        delay = (min(20.0, 2.0 ** (fails - 1)) if fails <= 5 else 60.0) * random.uniform(0.8, 1.2)
                        self._next_try[address] = time.monotonic() + delay
                        log.info(
                            "lights: keepalive connect %s failed (%d in a row) after %.1fs: %s",
                            address[-5:],
                            fails,
                            time.monotonic() - started,
                            _reason(exc),
                        )
                        continue
                    self._failures.pop(address, None)
                    self._next_try.pop(address, None)
                    log.info("lights: keepalive connected %s in %.1fs", address[-5:], time.monotonic() - started)
                    self._sessions[address] = Session(client, used=self._clock())
            await asyncio.sleep(interval)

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

    async def expire(self) -> None:
        """Drop sessions idle past the limit. A missing clock tick is harmless."""
        if self._idle_s <= 0:
            return
        cutoff = self._clock() - self._idle_s
        async with self._registry:
            rows = list(self._sessions.items())
        for address, session in rows:
            if session.used > cutoff:
                continue
            async with await self._lock_for(address):
                current = self._sessions.get(address)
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
