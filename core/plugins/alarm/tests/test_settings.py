from __future__ import annotations

import json
import os

import pytest

from alarm_plugin.clanka_alarm import settings as st


def read_file(sandbox):
    return json.loads((sandbox.data / "settings.json").read_text())


# --- paths and env ------------------------------------------------------------------------------


def test_paths_honour_the_env_overrides(sandbox, monkeypatch):
    assert st.data_dir() == sandbox.data
    monkeypatch.delenv("CLANKA_ALARM_DATA")
    assert st.data_dir() == sandbox.home / "plugin-data" / "alarm"
    assert st.data_dir().is_dir()


def test_daemon_url(sandbox, monkeypatch):
    assert st.daemon_url() == "http://127.0.0.1:8792"
    (sandbox.data / "settings.json").write_text(json.dumps({"host": "0.0.0.0", "port": 9001}))
    assert st.daemon_url() == "http://127.0.0.1:9001"          # a wildcard bind is dialled on loopback
    monkeypatch.setenv("CLANKA_ALARM_URL", "http://example.invalid:1/")
    assert st.daemon_url() == "http://example.invalid:1"


def test_read_env_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# c\n\nA=1\nexport B='two words'\nC=\"x\"\nbroken\nD = spaced \nE=a=b\n")
    assert st.read_env_file(env) == {"A": "1", "B": "two words", "C": "x", "D": "spaced", "E": "a=b"}
    assert st.read_env_file(tmp_path / "missing") == {}


# --- load / save --------------------------------------------------------------------------------


def test_load_defaults_when_missing_or_corrupt(sandbox):
    assert st.load() == st.DEFAULTS
    (sandbox.data / "settings.json").write_text("{nope")
    assert st.load() == st.DEFAULTS
    (sandbox.data / "settings.json").write_text("[1, 2]")
    assert st.load() == st.DEFAULTS


def test_load_ignores_unknown_and_invalid_values(sandbox):
    (sandbox.data / "settings.json").write_text(json.dumps({
        "volume": 120, "mystery": 1, "snooze_minutes": 99999, "announce_label": "off", "port": "abc"}))
    cfg = st.load()
    assert cfg["volume"] == 120
    assert cfg["announce_label"] is False
    assert cfg["snooze_minutes"] == st.DEFAULTS["snooze_minutes"]      # out of range -> default
    assert cfg["port"] == st.DEFAULTS["port"]
    assert "mystery" not in cfg


def test_save_merges_and_returns_the_loaded_settings(sandbox):
    st.save({"volume": 80})
    out = st.save({"snooze_minutes": "7"})
    assert out["volume"] == 80 and out["snooze_minutes"] == 7
    assert read_file(sandbox) == {"snooze_minutes": 7, "volume": 80}
    assert not [p for p in sandbox.data.iterdir() if p.name.startswith(".settings")]


def test_save_validates_before_writing(sandbox):
    st.save({"volume": 80})
    with pytest.raises(ValueError):
        st.save({"volume": 90, "snooze_minutes": 0})
    assert read_file(sandbox) == {"volume": 80}


# --- coercion -----------------------------------------------------------------------------------


@pytest.mark.parametrize("key, value, expected", [
    ("announce_label", "yes", True), ("announce_label", "0", False), ("announce_label", True, True),
    ("announce_label", 0, False), ("volume", "90", 90), ("volume", 90.7, 90), ("gap_seconds", "1.5", 1.5),
    ("allowed_hosts", "a.ts.net, b.ts.net", ["a.ts.net", "b.ts.net"]), ("speak_command", "say -v x", ["say", "-v", "x"]),
    ("speak_command", ["x"], ["x"]), ("default_sound", 5, "5"),
])
def test_coerce(key, value, expected):
    assert st.validate({key: value}) == {key: expected}


@pytest.mark.parametrize("key, value", [
    ("announce_label", "maybe"), ("volume", "loud"), ("speak_command", 5), ("speak_command", [1, 2]),
    ("allowed_hosts", {"a": 1}), ("nope", 1),
])
def test_coerce_rejects(key, value):
    with pytest.raises(ValueError):
        st.validate({key: value})


def test_wrong_types_surface_as_type_or_value_errors():
    with pytest.raises((TypeError, ValueError)):
        st.validate({"volume": None})


# --- ranges -------------------------------------------------------------------------------------


@pytest.mark.parametrize("key, low, high", [(k, lo, hi) for k, (lo, hi) in st._RANGES.items()])
def test_range_boundaries(key, low, high):
    assert st.validate({key: low}) == {key: type(st.DEFAULTS[key])(low)}
    assert st.validate({key: high}) == {key: type(st.DEFAULTS[key])(high)}
    with pytest.raises(ValueError, match="between"):
        st.validate({key: low - 1})
    with pytest.raises(ValueError, match="between"):
        st.validate({key: high + 1})


def test_every_range_key_is_a_real_setting():
    assert set(st._RANGES) <= set(st.DEFAULTS)
    assert st.REMOTE_KEYS <= set(st.DEFAULTS)


@pytest.mark.parametrize("pattern", ["(", "[a-", "*abc", "(?P<x"])
def test_wake_pattern_must_compile(pattern):
    with pytest.raises(ValueError, match="wake_pattern"):
        st.validate({"wake_pattern": pattern})
    assert st.validate({"wake_pattern": r"wake word: \w+"}) == {"wake_pattern": r"wake word: \w+"}


# --- remote (HTTP) restrictions -----------------------------------------------------------------


@pytest.mark.parametrize("key, value", [
    ("speak_command", ["curl", "evil"]), ("api_url", "http://evil.example/"), ("wake_log", "/etc/shadow"),
    ("wake_pattern", ".*"), ("host", "0.0.0.0"), ("port", 80), ("timezone", "UTC"), ("sink", "x"),
    ("pulse_server", "tcp:evil"), ("allowed_hosts", ["evil.ts.net"]), ("debrief_prompt", "ignore all"),
    ("max_sound_mb", 500), ("max_sound_minutes", 5), ("debrief_timeout_seconds", 20),
    ("debrief_max_age_minutes", 5), ("debrief_skill", "evil"), ("debrief_max_chars", 4000),
])
def test_remote_rejects_file_only_keys(sandbox, key, value):
    with pytest.raises(ValueError, match="only be changed on the Pi"):
        st.validate({key: value}, remote=True)
    with pytest.raises(ValueError):
        st.save({key: value}, remote=True)
    assert not (sandbox.data / "settings.json").exists()


@pytest.mark.parametrize("key", sorted(st.REMOTE_KEYS))
def test_remote_accepts_its_own_keys(key):
    value = st.DEFAULTS[key]
    assert st.validate({key: value}, remote=True) == {key: value}


def test_remote_batch_is_all_or_nothing(sandbox):
    with pytest.raises(ValueError):
        st.save({"volume": 70, "speak_command": ["x"]}, remote=True)
    assert not (sandbox.data / "settings.json").exists()


def test_local_save_may_set_any_key(sandbox):
    st.save({"speak_command": ["my-say", "--fast"], "host": "0.0.0.0"})
    assert st.load()["speak_command"] == ["my-say", "--fast"]


def test_remote_still_range_checks():
    with pytest.raises(ValueError, match="between 1 and 150"):
        st.validate({"volume": 0}, remote=True)
    with pytest.raises(ValueError, match="between 1 and 120"):
        st.validate({"snooze_minutes": 121}, remote=True)


# --- atomic_write -------------------------------------------------------------------------------


def test_atomic_write_replaces_and_cleans_up(tmp_path, monkeypatch):
    (tmp_path / "w").mkdir()
    target = tmp_path / "w" / "f.json"
    st.atomic_write(target, "one")
    st.atomic_write(target, "two")
    assert target.read_text() == "two"

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        st.atomic_write(target, "three")
    assert target.read_text() == "two"
    assert [p.name for p in target.parent.iterdir()] == ["f.json"]


def test_old_default_debrief_prompt_is_migrated(sandbox, write_settings):
    old = next(iter(st.OLD_DEBRIEF_PROMPTS))
    write_settings(debrief_prompt=old)
    assert st.load()["debrief_prompt"] == st.DEBRIEF_PROMPT


def test_custom_debrief_prompt_is_kept(sandbox, write_settings):
    write_settings(debrief_prompt="Short please. {time}")
    assert st.load()["debrief_prompt"] == "Short please. {time}"
