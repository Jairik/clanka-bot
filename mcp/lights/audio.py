"""Read-only Bluetooth audio state probe.

The Echo Dot is the Pi's A2DP sink and the BLE lights share its radio. The
lights container gets the host's shared Pulse socket read-only, and this
module asks PipeWire whether that sink is RUNNING. Anything else (IDLE,
SUSPENDED, a missing sink, no pactl, no socket) fails open as "not playing"
so the lights keep working instead of getting stuck behind a broken probe.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from typing import Callable, Optional

log = logging.getLogger("lights")

DEFAULT_SINK = "bluez_output.5C_41_5A_94_78_A3.1"
DEFAULT_TIMEOUT = 1.5
DEFAULT_TTL = 1.0


class AudioProbe:
    def __init__(
        self,
        sink: str = DEFAULT_SINK,
        *,
        pactl: str = "pactl",
        timeout: float = DEFAULT_TIMEOUT,
        ttl: float = DEFAULT_TTL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.sink = sink.strip()
        self._pactl = pactl
        self._timeout = timeout
        self._ttl = ttl
        self._clock = clock
        self._cached: Optional[bool] = None
        self._checked = float("-inf")
        self._warned = False

    async def playing(self) -> bool:
        """True only while the configured sink is RUNNING; failures are False."""
        if not self.sink:
            return False
        now = self._clock()
        if self._cached is not None and now - self._checked < self._ttl:
            return self._cached
        result = await self._query()
        self._cached = result
        self._checked = self._clock()
        return result

    async def _query(self) -> bool:
        try:
            proc = await asyncio.create_subprocess_exec(
                self._pactl,
                "--format=json",
                "list",
                "sinks",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            try:
                stdout, _ = await asyncio.wait_for(proc.communicate(), self._timeout)
            except TimeoutError:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await proc.communicate()
                raise
            if proc.returncode != 0:
                raise OSError(f"pactl exited {proc.returncode}")
            rows = json.loads(stdout or b"[]")
            if not isinstance(rows, list):
                raise ValueError("pactl sinks is not a list")
            for row in rows:
                if isinstance(row, dict) and row.get("name") == self.sink:
                    self._warned = False
                    return str(row.get("state", "")).upper() == "RUNNING"
            # The Echo is not in PipeWire: it cannot be playing. Treat as idle.
            self._warned = False
            return False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail open while audio is unknown
            if not self._warned:
                self._warned = True
                log.warning(
                    "lights: audio state unavailable for %s (%s); continuing keepalive",
                    self.sink,
                    type(exc).__name__,
                )
            return False
