"""The sound library: built-in tones plus the user's own files in ``plugin-data/alarm/sounds/``.

A sound is one file named ``<name>.<ext>``; drop an MP3 into the directory and it
is a sound. Imports (upload, local path, URL) are checked before they land:
known audio container, size cap, and (with ffprobe) a decodable audio stream no
longer than ``max_sound_minutes``. Built-ins are generated once with ``wave``
into ``builtin/`` so the repo carries no binaries and a broken custom file
always has a fallback.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Any, Optional

AUDIO_EXTS = (".mp3", ".wav", ".ogg", ".oga", ".opus", ".flac", ".m4a", ".aac")
BUILTINS = ("beep", "chime", "pulse")
RATE = 48000
_CONTENT_TYPES = {
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
    "audio/wave": ".wav", "audio/ogg": ".ogg", "audio/opus": ".opus", "audio/flac": ".flac",
    "audio/x-flac": ".flac", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".aac",
}


class SoundError(ValueError):
    pass


def clean_name(raw: str) -> str:
    name = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-_")
    name = re.sub(r"-{2,}", "-", name)[:40].strip("-_")
    if not name:
        raise SoundError("give the sound a name using letters, digits, - or _")
    return name


def _sniff(head: bytes) -> Optional[str]:
    """Container extension from magic bytes, or ``None``."""
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return ".wav"
    if head[:4] == b"OggS":
        return ".ogg"
    if head[:4] == b"fLaC":
        return ".flac"
    if head[4:8] == b"ftyp":
        return ".m4a"
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        # MPEG audio frame sync; ADTS AAC shares it (0xFFF1/0xFFF9).
        return ".aac" if (head[1] & 0xF6) == 0xF0 else ".mp3"
    return None


class SoundLibrary:
    def __init__(self, root: Path, settings):
        self.root = root
        self.user_dir = root / "sounds"
        self.builtin_dir = root / "builtin"
        self.index_path = root / "sounds.json"
        self.settings = settings
        self.user_dir.mkdir(parents=True, exist_ok=True)
        self.builtin_dir.mkdir(parents=True, exist_ok=True)
        self._index: dict[str, dict[str, Any]] = self._load_index()

    # -- index ----------------------------------------------------------------------------------

    def _load_index(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self.index_path.read_text())
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_index(self) -> None:
        from .settings import atomic_write
        atomic_write(self.index_path, json.dumps(self._index, indent=1, sort_keys=True) + "\n")

    # -- lookup ---------------------------------------------------------------------------------

    def _user_files(self) -> dict[str, Path]:
        found: dict[str, Path] = {}
        for path in sorted(self.user_dir.iterdir()):
            if path.is_file() and path.suffix.lower() in AUDIO_EXTS and not path.name.startswith("."):
                found.setdefault(path.stem.lower(), path)
        return found

    def builtin_path(self, name: str) -> Path:
        if name not in BUILTINS:
            raise SoundError(f"no built-in sound {name!r}")
        path = self.builtin_dir / f"{name}.wav"
        if not path.exists():
            _render_builtin(name, path)
        return path

    def resolve(self, name: Optional[str]) -> Path:
        """Path for a sound name (``None`` = default). Unknown names fall back to ``beep``."""
        name = (name or self.settings()["default_sound"] or "beep").lower()
        user = self._user_files().get(name)
        if user is not None:
            return user
        if name in BUILTINS:
            return self.builtin_path(name)
        return self.builtin_path("beep")

    def exists(self, name: str) -> bool:
        name = name.lower()
        return name in BUILTINS or name in self._user_files()

    def listing(self) -> list[dict[str, Any]]:
        default = (self.settings()["default_sound"] or "beep").lower()
        out = [{"name": n, "builtin": True, "default": n == default, "duration_s": None} for n in BUILTINS]
        for name, path in self._user_files().items():
            if name in BUILTINS:
                continue
            meta = self._index.get(name, {})
            out.append({
                "name": name, "builtin": False, "default": name == default, "file": path.name,
                "size": path.stat().st_size, "duration_s": meta.get("duration_s"),
                "source": meta.get("source"), "added": meta.get("added"),
            })
        return out

    def duration(self, path: Path) -> Optional[float]:
        """Seconds of audio, from the index, a WAV header or ffprobe."""
        meta = self._index.get(path.stem.lower())
        if meta and meta.get("file") == path.name and meta.get("duration_s"):
            return float(meta["duration_s"])
        if path.suffix.lower() == ".wav":
            try:
                with wave.open(str(path), "rb") as handle:
                    return handle.getnframes() / float(handle.getframerate())
            except (wave.Error, OSError, EOFError):
                pass
        return probe_duration(path)

    # -- mutation -------------------------------------------------------------------------------

    def remove(self, name: str) -> None:
        name = clean_name(name)
        if name in BUILTINS:
            raise SoundError("built-in sounds can't be removed")
        path = self._user_files().get(name)
        if path is None:
            raise SoundError(f"no sound named {name!r}")
        path.unlink()
        self._index.pop(name, None)
        self._save_index()

    def import_bytes(self, data: bytes, *, name: str, filename: str = "", source: str = "upload",
                     replace: bool = False) -> dict[str, Any]:
        fd, tmp = tempfile.mkstemp(prefix=".incoming-", dir=self.user_dir)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return self._adopt(Path(tmp), name=name, filename=filename, source=source, replace=replace)

    def import_url(self, url: str, *, name: str = "", replace: bool = False) -> dict[str, Any]:
        limit = int(self.settings()["max_sound_mb"]) * 1024 * 1024
        tmp, content_type, final_url = _download(url, limit, self.user_dir,
                                                 bool(self.settings().get("allow_private_downloads")))
        filename = Path(urllib.parse.urlparse(final_url).path).name
        if not Path(filename).suffix and content_type in _CONTENT_TYPES:
            filename += _CONTENT_TYPES[content_type]
        return self._adopt(tmp, name=name or Path(filename).stem or "download", filename=filename,
                           source=url, replace=replace)

    def _adopt(self, tmp: Path, *, name: str, filename: str, source: str, replace: bool) -> dict[str, Any]:
        try:
            name = clean_name(name or Path(filename).stem)
            if name in BUILTINS:
                raise SoundError(f"{name!r} is a built-in sound name; pick another")
            size = tmp.stat().st_size
            limit_mb = int(self.settings()["max_sound_mb"])
            if size == 0:
                raise SoundError("the file is empty")
            if size > limit_mb * 1024 * 1024:
                raise SoundError(f"the file is larger than {limit_mb} MB")
            with open(tmp, "rb") as handle:
                head = handle.read(16)
            ext = _sniff(head)
            claimed = Path(filename).suffix.lower()
            if ext is None and claimed in (".opus", ".oga") and head[:4] == b"OggS":
                ext = claimed
            if ext is None:
                raise SoundError("that isn't an audio file I know (mp3, wav, ogg, opus, flac, m4a, aac)")
            if ext == ".ogg" and claimed in (".opus", ".oga"):
                ext = claimed
            duration = probe_duration(tmp)
            if duration is None and ext == ".wav":
                try:
                    with wave.open(str(tmp), "rb") as handle:
                        duration = handle.getnframes() / float(handle.getframerate())
                except (wave.Error, OSError, EOFError, ZeroDivisionError):
                    duration = None
            max_minutes = float(self.settings()["max_sound_minutes"])
            if duration is not None and duration > max_minutes * 60:
                raise SoundError(f"the sound is {duration / 60:.1f} minutes long; the limit is {max_minutes:g}")
            if duration is not None and duration < 0.2:
                raise SoundError("the sound is shorter than 0.2 s")
            if duration is None:
                raise SoundError("couldn't read any audio from that file" if shutil.which("ffprobe")
                                 else "can't check that file's length without ffprobe (apt install ffmpeg)")
            existing = self._user_files().get(name)
            if existing is not None and not replace:
                raise SoundError(f"a sound named {name!r} exists; remove it or pass replace")
            final = self.user_dir / f"{name}{ext}"
            os.replace(tmp, final)
            if existing is not None and existing != final:
                existing.unlink(missing_ok=True)
            self._index[name] = {"file": final.name, "source": source[:500], "added": time.time(),
                                 "duration_s": round(duration, 2) if duration else None}
            self._save_index()
            return {"name": name, "file": final.name, "duration_s": self._index[name]["duration_s"]}
        finally:
            tmp.unlink(missing_ok=True)


# --- probing and download --------------------------------------------------------------------------


def probe_duration(path: Path) -> Optional[float]:
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "format=duration:stream=codec_type",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=20, check=False,
        )
        info = json.loads(out.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if not info.get("streams"):
        return None
    try:
        return float(info.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        return None


def _addr_ok(ip: str, allow_private: bool) -> bool:
    addr = ipaddress.ip_address(ip.split("%", 1)[0])
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast or addr.is_reserved:
        return False
    return allow_private or addr.is_global


def _check_host(url: str, allow_private: bool = False) -> None:
    """Refuse non-http(s) URLs and hosts that resolve to loopback, link-local or (by default) private
    addresses. ``_PeerChecked`` repeats the check on the socket actually connected, which closes the
    DNS-rebinding gap between this lookup and urllib's own."""
    parts = urllib.parse.urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SoundError("only http(s) URLs can be downloaded")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise SoundError(f"can't resolve {parts.hostname}: {exc}") from None
    except ValueError as exc:
        raise SoundError(f"bad URL: {exc}") from None
    for info in infos:
        if not _addr_ok(info[4][0], allow_private):
            raise SoundError("downloads from loopback, link-local or private addresses are refused "
                             "(allow_private_downloads lets LAN/tailnet hosts through)")


def _peer_checked(base, allow_private: bool):
    class _PeerChecked(base):
        def connect(self):
            super().connect()
            peer = self.sock.getpeername()[0]
            if not _addr_ok(peer, allow_private):
                self.sock.close()
                raise SoundError(f"refusing to download from {peer}")
    return _PeerChecked


def _opener(allow_private: bool) -> urllib.request.OpenerDirector:
    http_conn = _peer_checked(http.client.HTTPConnection, allow_private)
    https_conn = _peer_checked(http.client.HTTPSConnection, allow_private)

    class _Http(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(http_conn, req)

    class _Https(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(https_conn, req, context=self._context)

    class _Redirect(urllib.request.HTTPRedirectHandler):
        max_redirections = 4

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            _check_host(newurl, allow_private)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    # ProxyHandler({}) ignores *_proxy variables, so the peer check sees the real server.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _Http, _Https, _Redirect)


def _download(url: str, limit: int, into: Path, allow_private: bool = False) -> tuple[Path, str, str]:
    _check_host(url, allow_private)
    opener = _opener(allow_private)
    request = urllib.request.Request(url, headers={"User-Agent": "clanka-alarm/0.1", "Accept": "audio/*,*/*;q=0.5"})
    fd, tmp = tempfile.mkstemp(prefix=".download-", dir=into)
    path = Path(tmp)
    handle = os.fdopen(fd, "wb")  # own the fd at once, so a failed open() below can't leak it
    try:
        with handle, opener.open(request, timeout=60) as response:
            declared = response.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > limit:
                raise SoundError(f"the file is larger than {limit // (1024 * 1024)} MB")
            total = 0
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise SoundError(f"the file is larger than {limit // (1024 * 1024)} MB")
                handle.write(chunk)
            content_type = (response.headers.get_content_type() or "").lower()
            return path, content_type, response.geturl()
    except SoundError:
        path.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, OSError, ValueError) as exc:
        path.unlink(missing_ok=True)
        raise SoundError(f"download failed: {exc}") from None


# --- built-in tones ----------------------------------------------------------------------------


def _render_builtin(name: str, path: Path) -> None:
    samples: list[float] = []

    def tone(freqs, seconds, amp=0.5, decay=0.0, fade=0.006):
        n = int(RATE * seconds)
        f = int(RATE * fade)
        for i in range(n):
            t = i / RATE
            env = math.exp(-decay * t) if decay else 1.0
            if i < f:
                env *= i / f
            elif i > n - f:
                env *= max(0.0, (n - i) / f)
            value = sum(math.sin(2 * math.pi * fr * t) * w for fr, w in freqs)
            samples.append(amp * env * value)

    def silence(seconds):
        samples.extend([0.0] * int(RATE * seconds))

    if name == "beep":          # the classic four-beep alarm clock
        for _ in range(4):
            tone([(1000, 0.85), (2000, 0.15)], 0.09)
            silence(0.06)
        silence(0.55)
    elif name == "chime":       # soft rising bell triad
        for freq in (659.25, 783.99, 1046.5):
            tone([(freq, 0.7), (freq * 2, 0.2), (freq * 3, 0.1)], 0.7, amp=0.45, decay=4.0)
        silence(0.6)
    elif name == "pulse":       # two-tone siren-ish pulse
        for _ in range(3):
            tone([(880, 1.0)], 0.18)
            tone([(1320, 1.0)], 0.18)
        silence(0.4)
    else:
        raise SoundError(f"no built-in sound {name!r}")
    tmp = path.with_suffix(".tmp")
    with wave.open(str(tmp), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes(b"".join(struct.pack("<h", int(max(-1.0, min(1.0, s)) * 32000)) for s in samples))
    os.replace(tmp, path)
