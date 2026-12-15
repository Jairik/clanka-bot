from __future__ import annotations

import os
import threading
import time

import pytest

from alarm_plugin.clanka_alarm.wakewatch import LogWatcher

PATTERN = r"wake word: phrase detected"
HIT = "2026-12-14 06:59:01 INFO voice: wake word: phrase detected (score 0.9)\n"
PAD = "x" * 300 + "\n"          # makes the file big enough that a truncated rewrite is visibly smaller


class Probe:
    def __init__(self):
        self.count = 0
        self.event = threading.Event()
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            self.count += 1
        self.event.set()

    def wait(self, n=1, timeout=3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.count >= n:
                return True
            time.sleep(0.01)
        return False

    def settle(self, seconds=0.15):
        time.sleep(seconds)           # several polls (poll=0.02) to catch any extra callbacks
        return self.count


@pytest.fixture
def log(tmp_path):
    path = tmp_path / "agent.log"
    path.write_text("")
    return path


@pytest.fixture
def watch(log):
    probe = Probe()
    watcher = LogWatcher(log, PATTERN, probe, poll=0.02)
    watcher.probe = probe
    yield watcher
    watcher.stop()


def append(path, text):
    with open(path, "a") as f:
        f.write(text)


def test_a_matching_line_calls_on_wake_once(watch, log):
    watch.start()
    assert watch.running
    time.sleep(0.1)
    append(log, "noise\n" + HIT + "more noise\n")
    assert watch.probe.wait(1)
    assert watch.probe.settle() == 1


def test_each_matching_line_counts(watch, log):
    watch.start()
    time.sleep(0.1)
    append(log, HIT + HIT)
    assert watch.probe.wait(2)
    append(log, HIT)
    assert watch.probe.wait(3)
    assert watch.probe.settle() == 3


def test_lines_present_before_start_are_ignored(watch, log):
    append(log, HIT + HIT)
    watch.start()
    assert watch.probe.settle(0.2) == 0
    append(log, "unrelated\n")
    assert watch.probe.settle() == 0
    append(log, HIT)
    assert watch.probe.wait(1)


def test_non_matching_lines_never_fire(watch, log):
    watch.start()
    time.sleep(0.1)
    append(log, "wake word: nothing here\nphrase detected\n")
    assert watch.probe.settle() == 0


def test_a_partial_line_waits_for_its_newline(watch, log):
    watch.start()
    time.sleep(0.1)
    append(log, HIT.rstrip("\n"))
    assert watch.probe.settle() == 0
    append(log, "\n")
    assert watch.probe.wait(1)
    assert watch.probe.settle() == 1


def test_a_line_split_across_writes_matches_once(watch, log):
    watch.start()
    time.sleep(0.1)
    append(log, "2026 INFO wake word: ph")
    time.sleep(0.1)
    append(log, "rase detected\n")
    assert watch.probe.wait(1)
    assert watch.probe.settle() == 1


def test_truncation_is_followed(watch, log):
    watch.start()
    time.sleep(0.1)
    append(log, PAD * 3 + HIT)
    assert watch.probe.wait(1)
    log.write_text(HIT)                       # same inode, shorter than the read offset
    assert watch.probe.wait(2)
    assert watch.probe.settle() == 2


def test_rotation_is_followed(watch, log):
    watch.start()
    time.sleep(0.1)
    append(log, HIT)
    assert watch.probe.wait(1)
    os.rename(log, log.with_name("agent.log.1"))
    log.write_text(PAD + HIT)                 # a brand-new file: its lines are all new
    assert watch.probe.wait(2)
    append(log, HIT)
    assert watch.probe.wait(3)
    assert watch.probe.settle() == 3


def test_a_log_that_appears_after_start_is_picked_up(tmp_path):
    path = tmp_path / "later.log"
    probe = Probe()
    watcher = LogWatcher(path, PATTERN, probe, poll=0.02)
    watcher.start()
    try:
        time.sleep(0.1)
        path.write_text("first line\n")      # created after start; its first poll opens at the end
        time.sleep(0.15)
        append(path, HIT)
        assert probe.wait(1)
    finally:
        watcher.stop()


def test_a_failing_callback_does_not_kill_the_watcher(log):
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")

    watcher = LogWatcher(log, PATTERN, flaky, poll=0.02)
    watcher.start()
    try:
        time.sleep(0.1)
        append(log, HIT)
        time.sleep(0.2)
        append(log, HIT)
        deadline = time.monotonic() + 3
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(calls) == 2 and watcher.running
    finally:
        watcher.stop()


def test_start_is_idempotent_and_stop_clears_running(watch, log):
    watch.start()
    first = watch._thread
    watch.start()
    assert watch._thread is first
    watch.stop()
    assert not watch.running
    watch.stop()                               # stopping twice is fine
    assert not watch.running


def test_stopped_watcher_stays_quiet(watch, log):
    watch.start()
    time.sleep(0.1)
    watch.stop()
    time.sleep(0.1)
    append(log, HIT)
    assert watch.probe.settle(0.2) == 0


def test_restart_follows_from_the_new_end(watch, log):
    watch.start()
    watch.stop()
    append(log, HIT)                           # written while stopped: never counts
    watch.start()
    assert watch.running
    assert watch.probe.settle(0.2) == 0
    append(log, HIT)
    assert watch.probe.wait(1)
    assert watch.probe.settle() == 1


def test_stop_does_not_block_on_a_callback_that_holds_a_lock(log):
    """stop() never joins, so a callback waiting for the caller's lock cannot deadlock it."""
    lock = threading.RLock()
    entered = threading.Event()

    def on_wake():
        entered.set()
        with lock:
            pass

    watcher = LogWatcher(log, PATTERN, on_wake, poll=0.02)
    watcher.start()
    time.sleep(0.1)
    with lock:
        append(log, HIT)
        assert entered.wait(3)
        t0 = time.monotonic()
        watcher.stop()                          # callback is blocked on `lock`, which we hold
        assert time.monotonic() - t0 < 1.0
        assert not watcher.running
