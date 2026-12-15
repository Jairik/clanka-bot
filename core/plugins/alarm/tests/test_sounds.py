from __future__ import annotations

import http.client
import shutil
import socket
import urllib.request
import wave

import pytest

from alarm_plugin.clanka_alarm import sounds as sounds_mod
from alarm_plugin.clanka_alarm.sounds import BUILTINS, SoundError, SoundLibrary, clean_name

needs_ffprobe = pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe not installed")


@pytest.fixture
def lib(sandbox, cfg):
    return SoundLibrary(sandbox.data, lambda: cfg)


# --- names --------------------------------------------------------------------------------------


@pytest.mark.parametrize("raw, name", [
    ("Rooster", "rooster"),
    ("  My Sound!! ", "my-sound"),
    ("a--b", "a-b"),
    ("_x_", "x"),
    ("../etc/passwd", "etc-passwd"),
    ("snake_case-ok", "snake_case-ok"),
    ("Ünï côdé", "n-c-d"),
    ("x" * 100, "x" * 40),
])
def test_clean_name(raw, name):
    assert clean_name(raw) == name


@pytest.mark.parametrize("raw", ["", "   ", "!!!", "---", None])
def test_clean_name_rejects_empty(raw):
    with pytest.raises(SoundError):
        clean_name(raw)


# --- built-ins ----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", BUILTINS)
def test_builtins_render_valid_wavs(lib, name):
    path = lib.builtin_path(name)
    assert path.parent == lib.builtin_dir and path.suffix == ".wav"
    with wave.open(str(path), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, sounds_mod.RATE)
        assert 1.0 < w.getnframes() / w.getframerate() < 5.0
    assert lib.builtin_path(name) == path          # cached: second call reuses the file
    assert not list(lib.builtin_dir.glob("*.tmp"))


def test_unknown_builtin(lib):
    with pytest.raises(SoundError, match="no built-in"):
        lib.builtin_path("klaxon")


def test_listing_has_builtins_and_marks_default(lib, cfg):
    cfg["default_sound"] = "chime"
    listing = lib.listing()
    assert [s["name"] for s in listing] == list(BUILTINS)
    assert [s["name"] for s in listing if s["default"]] == ["chime"]
    assert all(s["builtin"] for s in listing)


# --- resolve ------------------------------------------------------------------------------------


def test_resolve_falls_back_to_beep(lib):
    beep = lib.builtin_path("beep")
    assert lib.resolve("no-such-sound") == beep
    assert lib.resolve(None) == beep
    assert lib.resolve("CHIME") == lib.builtin_path("chime")


def test_resolve_default_setting_and_unknown_default(lib, cfg):
    cfg["default_sound"] = "pulse"
    assert lib.resolve(None) == lib.builtin_path("pulse")
    cfg["default_sound"] = "deleted-long-ago"
    assert lib.resolve(None) == lib.builtin_path("beep")


# --- import_bytes -------------------------------------------------------------------------------


@needs_ffprobe
def test_import_accepts_a_wav_and_lists_it(lib, make_wav):
    info = lib.import_bytes(make_wav(0.5), name="My Rooster", filename="x.wav")
    assert info["name"] == "my-rooster" and info["file"] == "my-rooster.wav"
    assert info["duration_s"] == pytest.approx(0.5, abs=0.05)
    assert (lib.user_dir / "my-rooster.wav").is_file()
    listed = {s["name"]: s for s in lib.listing()}
    assert listed["my-rooster"]["builtin"] is False
    assert listed["my-rooster"]["source"] == "upload"
    assert listed["my-rooster"]["size"] > 0
    assert lib.exists("MY-ROOSTER")
    assert lib.resolve("my-rooster") == lib.user_dir / "my-rooster.wav"
    assert lib.duration(lib.resolve("my-rooster")) == pytest.approx(0.5, abs=0.05)
    assert not list(lib.user_dir.glob(".incoming-*"))


@needs_ffprobe
def test_import_name_defaults_to_the_filename(lib, make_wav):
    assert lib.import_bytes(make_wav(), name="", filename="Door Bell.wav")["name"] == "door-bell"


@needs_ffprobe
def test_index_survives_a_reload(sandbox, cfg, lib, make_wav):
    lib.import_bytes(make_wav(), name="bell")
    again = SoundLibrary(sandbox.data, lambda: cfg)
    assert {s["name"]: s.get("source") for s in again.listing()}["bell"] == "upload"


@pytest.mark.parametrize("data, why", [
    (b"this is definitely not audio at all", "isn't an audio file"),
    (b"\x00" * 64, "isn't an audio file"),
    (b"<html>nope</html>", "isn't an audio file"),
    (b"", "empty"),
])
def test_import_rejects_non_audio_and_empty(lib, data, why):
    with pytest.raises(SoundError, match=why):
        lib.import_bytes(data, name="x", filename="x.wav")
    assert lib.listing() == [s for s in lib.listing() if s["builtin"]]
    assert not list(lib.user_dir.iterdir())          # nothing left behind, not even the temp file


@needs_ffprobe
def test_import_rejects_a_valid_header_with_garbage_audio(lib):
    with pytest.raises(SoundError, match="couldn't read any audio"):
        lib.import_bytes(b"ID3" + b"\x03\x00\x00\x00\x00\x00\x00" + b"junk" * 50, name="x")
    with pytest.raises(SoundError):
        lib.import_bytes(b"RIFF\x04\x00\x00\x00WAVEjunkjunk", name="x")
    assert not list(lib.user_dir.iterdir())


def test_import_rejects_too_large(lib, cfg, make_wav):
    cfg["max_sound_mb"] = 0                          # anything non-empty is over the cap
    with pytest.raises(SoundError, match="larger than 0 MB"):
        lib.import_bytes(make_wav(), name="big")
    assert not list(lib.user_dir.iterdir())


def test_import_rejects_over_one_megabyte(lib, cfg, make_wav):
    cfg["max_sound_mb"] = 1
    with pytest.raises(SoundError, match="larger than 1 MB"):
        lib.import_bytes(make_wav(seconds=70, rate=8000), name="big")      # ~1.1 MB of silence-ish PCM


@needs_ffprobe
def test_import_rejects_too_long_and_too_short(lib, cfg, make_wav):
    cfg["max_sound_minutes"] = 0.01                  # 0.6 s
    with pytest.raises(SoundError, match="limit"):
        lib.import_bytes(make_wav(1.5), name="long")
    cfg["max_sound_minutes"] = 15
    with pytest.raises(SoundError, match="shorter than 0.2"):
        lib.import_bytes(make_wav(0.05), name="short")


@pytest.mark.parametrize("name", BUILTINS + ("Beep", "CHIME"))
def test_import_rejects_builtin_names(lib, make_wav, name):
    with pytest.raises(SoundError, match="built-in"):
        lib.import_bytes(make_wav(), name=name)
    assert not list(lib.user_dir.iterdir())


@needs_ffprobe
def test_import_duplicate_needs_replace(lib, make_wav):
    lib.import_bytes(make_wav(0.5), name="bell")
    with pytest.raises(SoundError, match="exists"):
        lib.import_bytes(make_wav(0.7), name="bell")
    assert lib.duration(lib.user_dir / "bell.wav") == pytest.approx(0.5, abs=0.05)
    again = lib.import_bytes(make_wav(0.7), name="bell", replace=True)
    assert again["duration_s"] == pytest.approx(0.7, abs=0.05)
    assert [s["name"] for s in lib.listing() if not s["builtin"]] == ["bell"]
    assert not list(lib.user_dir.glob(".incoming-*"))


def test_import_with_a_name_that_cleans_to_nothing(lib, make_wav):
    with pytest.raises(SoundError, match="name"):
        lib.import_bytes(make_wav(), name="!!!", filename="")


# --- remove -------------------------------------------------------------------------------------


@needs_ffprobe
def test_remove(lib, make_wav):
    lib.import_bytes(make_wav(), name="bell")
    lib.remove("Bell")
    assert not (lib.user_dir / "bell.wav").exists()
    assert not lib.exists("bell")
    assert "bell" not in lib._index
    with pytest.raises(SoundError, match="no sound named"):
        lib.remove("bell")


def test_remove_builtin_is_refused(lib):
    with pytest.raises(SoundError, match="built-in"):
        lib.remove("beep")


def test_dropped_in_files_become_sounds(lib, make_wav):
    (lib.user_dir / "Dropped.WAV").write_bytes(make_wav())
    (lib.user_dir / ".hidden.wav").write_bytes(make_wav())
    (lib.user_dir / "notes.txt").write_text("x")
    names = [s["name"] for s in lib.listing() if not s["builtin"]]
    assert names == ["dropped"]
    assert lib.resolve("dropped").name == "Dropped.WAV"


# --- downloads: no network ----------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/x.mp3",
    "http://127.0.0.1:8792/api/state",
    "http://[::1]/x.mp3",
    "http://169.254.169.254/latest/meta-data",
    "http://[fe80::1]/x.mp3",
    "http://0.0.0.0/x.mp3",
    "http://224.0.0.1/x.mp3",
    "http://10.0.0.5/x.mp3",
    "http://192.168.1.20/x.mp3",
    "http://172.16.5.5/x.mp3",
    "http://100.64.0.7/x.mp3",                 # tailnet / CGNAT
    "http://[::ffff:127.0.0.1]/x.mp3",         # IPv4-mapped loopback
    "http://[::ffff:10.0.0.5]/x.mp3",
    "http://localhost/x.mp3",
])
def test_check_host_refuses_non_global_addresses(url):
    with pytest.raises(SoundError):
        sounds_mod._check_host(url)


@pytest.mark.parametrize("url", ["http://10.0.0.5/x.mp3", "http://192.168.1.20/x.mp3", "http://100.64.0.7/x.mp3"])
def test_check_host_allow_private_lets_lan_through(url):
    sounds_mod._check_host(url, allow_private=True)


@pytest.mark.parametrize("url", ["http://127.0.0.1/x", "http://[::1]/x", "http://169.254.169.254/x",
                                 "http://[::ffff:127.0.0.1]/x", "http://0.0.0.0/x"])
def test_allow_private_never_allows_loopback_or_link_local(url):
    with pytest.raises(SoundError):
        sounds_mod._check_host(url, allow_private=True)


@pytest.mark.parametrize("url", ["http://8.8.8.8/x.mp3", "https://1.1.1.1/x.mp3", "http://[2606:4700::1111]/x"])
def test_check_host_accepts_public_literals(url):
    sounds_mod._check_host(url)                 # IP literals: no DNS, no connection


@pytest.mark.parametrize("url", ["ftp://example.com/x.mp3", "file:///etc/passwd", "javascript:alert(1)", "http:///x",
                                 "", "example.com/x.mp3"])
def test_check_host_refuses_other_schemes(url):
    with pytest.raises(SoundError, match="http"):
        sounds_mod._check_host(url)


def test_import_url_refuses_loopback_before_connecting(lib, cfg, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no network allowed")
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", boom)
    monkeypatch.setattr(http.client.HTTPConnection, "connect", boom)
    for allow in (False, True):
        cfg["allow_private_downloads"] = allow
        with pytest.raises(SoundError):
            lib.import_url("http://127.0.0.1:9/rooster.mp3")
    assert not list(lib.user_dir.iterdir())


def test_redirect_to_a_private_address_is_refused():
    handler = sounds_mod._opener(False)
    redirect = next(h for h in handler.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
    req = urllib.request.Request("http://8.8.8.8/x.mp3")
    with pytest.raises(SoundError):
        redirect.redirect_request(req, None, 302, "Found", {}, "http://10.0.0.5/x.mp3")
    with pytest.raises(SoundError):
        redirect.redirect_request(req, None, 302, "Found", {}, "http://[::ffff:127.0.0.1]/x.mp3")


def test_the_connected_peer_is_checked_too():
    """DNS rebinding: even if the lookup passed, connecting to a loopback peer is refused."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        conn = sounds_mod._peer_checked(http.client.HTTPConnection, False)("127.0.0.1", listener.getsockname()[1])
        with pytest.raises(SoundError, match="refusing"):
            conn.connect()


def test_probe_duration_of_a_missing_file_is_none(tmp_path):
    assert sounds_mod.probe_duration(tmp_path / "nope.wav") is None
