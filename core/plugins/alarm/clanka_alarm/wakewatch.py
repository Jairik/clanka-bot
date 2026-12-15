"""Pause a ringing alarm when Hermes hears its wake word, so the spoken "stop" is captured.

Hermes has no plugin hook for wake detection, but the voice surface logs
``wake word: phrase detected`` to ``<HERMES_HOME>/logs/agent.log``. While
something rings, this thread follows that file from its current end (old lines
never count) and calls ``on_wake`` for each new match. It copes with rotation
and truncation. If the line ever changes, ringing simply isn't paused: the
listen gaps, chat, CLI and web page still work.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("alarm.wake")


class LogWatcher:
    def __init__(self, path: Path, pattern: str, on_wake: Callable[[], None], poll: float = 0.25):
        self.path = path
        self.pattern = re.compile(pattern)
        self.on_wake = on_wake
        self.poll = poll
        self._lock = threading.Lock()
        self._stop: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._stop is not None and self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Start following the log. Each run has its own stop event, so a stop() that the old
        thread hasn't noticed yet never swallows a new start()."""
        with self._lock:
            if self._stop is not None and self._thread is not None and self._thread.is_alive():
                return
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(self._stop,), name="alarm-wake-watch",
                                            daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """Signal the current run to end. Never joins: callers may hold locks ``on_wake`` needs."""
        with self._lock:
            if self._stop is not None:
                self._stop.set()
            self._stop, self._thread = None, None

    def _open(self, at_end: bool):
        try:
            handle = open(self.path, "rb")
        except OSError:
            return None, None
        if at_end:
            handle.seek(0, os.SEEK_END)
        return handle, os.fstat(handle.fileno()).st_ino

    def _run(self, stop: threading.Event) -> None:
        handle, inode = self._open(at_end=True)
        buffer = b""
        try:
            while not stop.wait(self.poll):
                if handle is None:
                    handle, inode = self._open(at_end=True)
                    continue
                chunk = handle.read(256 * 1024)
                if chunk:
                    buffer += chunk
                    *lines, buffer = buffer.split(b"\n")
                    for line in lines:
                        if stop.is_set():
                            break
                        if self.pattern.search(line.decode("utf-8", errors="replace")):
                            log.info("wake word heard while ringing")
                            try:
                                self.on_wake()
                            except Exception as exc:  # noqa: BLE001
                                log.warning("wake callback failed: %s", exc)
                    continue
                try:
                    stat = os.stat(self.path)
                except OSError:
                    continue
                if stat.st_ino != inode or stat.st_size < handle.tell():
                    # Rotated or truncated: the new file's lines are all new.
                    handle.close()
                    handle, inode = self._open(at_end=False)
                    buffer = b""
        finally:
            if handle is not None:
                handle.close()
