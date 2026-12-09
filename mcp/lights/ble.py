"""One resident Bleak session per saved controller.

The legacy Go assistant already kept a long-lived ``ble.py`` helper and this
module preserves its proven behaviour: a client stays connected after a write,
a lost link is dropped and retried once, and idle clients are released. The
difference is that there is no second process hop: the MCP server and the
Bleak loop live in the same process, so two successive operations reuse one
connection and a reconnect happens in place.

Bleak is imported lazily so the protocol, device and MCP tests do not need a
Bluetooth stack or the dependency installed.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional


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
    ) -> None:
        self._factory = client_factory or _default_client
        self._idle_s = idle_s
        self._clock = clock
        self._sessions: dict[str, Session] = {}
        self._lock = asyncio.Lock()

    @property
    def sessions(self) -> dict[str, Session]:
        return self._sessions

    async def write(self, address: str, characteristic: str, payload: bytes) -> None:
        if not address:
            raise ValueError("missing address")
        async with self._lock:
            last_error: Optional[BaseException] = None
            for attempt in range(2):
                session = self._sessions.get(address)
                if session is None or not connected(session.client):
                    await self._drop(address)
                    client = self._factory(address, timeout=10)
                    try:
                        await client.connect()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - the reason is reported
                        last_error = exc
                        if attempt:
                            raise
                        continue
                    session = Session(client, used=self._clock())
                    self._sessions[address] = session
                session.used = self._clock()
                try:
                    await session.client.write_gatt_char(characteristic, payload, response=False)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - retried once, then raised
                    last_error = exc
                    await self._drop(address)
                    if attempt:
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
