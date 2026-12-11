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
        self._lock = asyncio.Lock()

    @property
    def sessions(self) -> dict[str, Session]:
        return self._sessions

    async def write(
        self, address: str, characteristic: str, payload: bytes, deadline: Optional[float] = None
    ) -> None:
        if not address:
            raise ValueError("missing address")
        async with self._lock:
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
                if session is None or not connected(session.client):
                    await self._drop(address)
                    # Cleanup can await Bleak's disconnect reply; re-check the
                    # budget before starting a fresh connect.
                    timeout = remaining()
                    client = self._factory(address, timeout=timeout)
                    # Constructing a Bleak client captures its timeout, so a
                    # later attribute write is ignored by the BlueZ backend.
                    # Enforce what is left around the connect itself.
                    timeout = remaining()
                    started = time.monotonic()
                    connect_task = asyncio.create_task(client.connect())
                    try:
                        # Shield the task: Bleak's BlueZ cleanup awaits a D-Bus
                        # disconnect reply, so cancelling it here would keep the
                        # caller past the budget. Abandon it at the deadline and
                        # let the done callback close the client.
                        await asyncio.wait_for(asyncio.shield(connect_task), timeout)
                    except TimeoutError as exc:
                        connect_task.add_done_callback(
                            lambda task, c=client, a=address: self._abandon(task, c, a)
                        )
                        log.warning("lights: connect attempt %d exceeded %.1fs", attempt + 1, time.monotonic() - started)
                        # A backend timeout can happen before our budget is
                        # spent; retry while there is time and attempts left.
                        if not last:
                            try:
                                remaining()
                            except TimeoutError:
                                raise
                            last_error = exc
                            continue
                        raise
                    except asyncio.CancelledError:
                        connect_task.add_done_callback(
                            lambda task, c=client, a=address: self._abandon(task, c, a)
                        )
                        log.warning("lights: connect attempt %d cancelled after %.1fs", attempt + 1, time.monotonic() - started)
                        raise
                    except Exception as exc:  # noqa: BLE001 - the reason is reported
                        log.warning("lights: connect attempt %d failed after %.1fs: %s", attempt + 1, time.monotonic() - started, _reason(exc))
                        last_error = exc
                        if last:
                            raise
                        continue
                    log.info("lights: connected on attempt %d in %.1fs", attempt + 1, time.monotonic() - started)
                    session = Session(client, used=self._clock())
                    self._sessions[address] = session
                session.used = self._clock()
                remaining()
                try:
                    await session.client.write_gatt_char(characteristic, payload, response=False)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - a duplicate write is not safe
                    # A write can fail after the controller received it. Retrying
                    # would resend the command, so drop the link and report it;
                    # the next request reconnects.
                    log.warning("lights: write failed: %s", _reason(exc))
                    await self._drop(address)
                    raise
            if last_error is not None:
                raise last_error
            raise OSError("disconnected")

    async def close(self, address: str) -> None:
        async with self._lock:
            await self._drop(address)

    async def close_all(self) -> None:
        async with self._lock:
            for address in list(self._sessions):
                await self._drop(address)

    async def expire(self) -> None:
        """Drop sessions idle past the limit. A missing clock tick is harmless."""
        cutoff = self._clock() - self._idle_s
        async with self._lock:
            for address, session in list(self._sessions.items()):
                if session.used <= cutoff:
                    await self._drop(address)

    async def run_idle_expiry(self, interval: float = 1.0) -> None:
        while True:
            await asyncio.sleep(interval)
            await self.expire()

    def _abandon(self, task: asyncio.Task, client, address: str) -> None:
        """Retrieve an abandoned connect result and close it only if unused."""
        try:
            task.exception()
        except BaseException:  # noqa: BLE001 - the reason was already logged
            pass
        asyncio.create_task(self._abandon_close(address, client))

    async def _abandon_close(self, address: str, client) -> None:
        async with self._lock:
            # BlueZ disconnects the device link, not one client. Never close an
            # abandoned client while a newer session owns the same address.
            if address in self._sessions:
                return
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001 - a failed discard is not actionable
                pass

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
