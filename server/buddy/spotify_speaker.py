"""Spotify through Buddy's own speaker (the radio), using the real Spotify app on the Mac (Dec 2026).

Why not librespot any more: since 6 Dec 2026 Spotify refuses song keys to librespot for newer accounts (theirs among
them: every track failed with "audio key error"; librespot issue #1649, no fix). So the official Spotify app plays,
and "Buddy Audio" (tools/audiotap.swift, a tiny helper built here with swiftc) takes the Spotify app's sound with
macOS's own process tap, muted on the Mac, and hands it to Buddy on 127.0.0.1:8771. This streams it to the desk unit,
the same way as the folder music. spotify.py tells the Spotify app what to play (Spotify's Web API, on this Mac's
Spotify device).

While Buddy speaks (or an alarm rings, or a call), Spotify is paused through the Web API and carries on after; while
you're talking to Buddy it just dips. "Stop", "off" and "pause" pause Spotify.

macOS asks once whether "Buddy Audio" may capture audio from other apps (Privacy & Security, Screen & System Audio
Recording). Until it's allowed the helper only hears silence, and Buddy says so. Costs: nothing on the board (it gets
music as for the folder); on the Mac the helper is tiny, plus the Spotify app itself.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import subprocess
import time
from pathlib import Path

import numpy as np

log = logging.getLogger("buddy.spotify")

TAP_PORT = 8771
APP_NAME = "Buddy Audio"
SOURCE = Path(__file__).resolve().parents[1] / "tools" / "audiotap.swift"
SPOTIFY_APP = Path("/Applications/Spotify.app")
GAP_S = 1.5  # this long without sound: Spotify's paused (or between songs), so the stream to the board ends
PREROLL_S = 0.4  # sound gathered before a stream starts, so a Wi-Fi hiccup doesn't make a gap
TICK_S = 0.25  # with no sound from the tap, Buddy still checks this often (to carry on after speaking, end streams)
STOP_HOLD_S = 3.0  # after stop/off, sound still arriving is the song's tail: never a reason to pause-then-resume
SILENT = 1e-4  # quieter than this (RMS, full scale 1.0) counts as nothing playing
INFO_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>local.buddy.audio</string>
<key>CFBundleName</key><string>Buddy Audio</string>
<key>CFBundleExecutable</key><string>buddy-audio</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>1.0</string>
<key>LSUIElement</key><true/>
<key>LSMinimumSystemVersion</key><string>26.0</string>
<key>NSAudioCaptureUsageDescription</key><string>Buddy plays Spotify's sound on your radio instead of the Mac's speakers.</string>
</dict></plist>
"""


def computer_name() -> str:
    """The Mac's name, which is what its Spotify app is called in Spotify's list of devices."""
    try:
        return subprocess.run(["scutil", "--get", "ComputerName"], capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def same_name(a: str, b: str) -> bool:
    def n(s):
        return re.sub(r"[^a-z0-9]", "", (s or "").lower().replace("\u2019", "'"))
    return bool(n(a)) and n(a) == n(b)


class Resampler:
    """Float stereo at the Mac's rate -> mono 16-bit at the board's rate (soxr; a plain one if it's missing)."""

    def __init__(self, in_rate: int, out_rate: int, channels: int = 2):
        self.in_rate, self.out_rate, self.channels = in_rate, out_rate, max(1, channels)
        self.stream = None
        try:
            import soxr
            self.stream = soxr.ResampleStream(in_rate, out_rate, 1, dtype="float32", quality="HQ")
        except Exception:  # noqa: BLE001
            self.pos, self.last = 0.0, 0.0

    def mono(self, raw: bytes) -> np.ndarray:
        x = np.frombuffer(raw[: len(raw) - len(raw) % (4 * self.channels)], dtype="<f4")
        return x.reshape(-1, self.channels).mean(axis=1).astype(np.float32) if self.channels > 1 else x

    def process(self, mono: np.ndarray, gain: float = 1.0) -> bytes:
        if self.stream is not None:
            y = self.stream.resample_chunk(mono)
        else:
            step = self.in_rate / self.out_rate
            src = np.concatenate([[self.last], mono])
            idx = np.arange(self.pos, len(src) - 1, step)
            y = np.interp(idx, np.arange(len(src)), src) if len(idx) else np.zeros(0, np.float32)
            self.pos = (idx[-1] + step - (len(src) - 1)) if len(idx) else self.pos - (len(src) - 1)
            self.last = src[-1]
        return (np.clip(y * gain, -1.0, 1.0) * 32000).astype("<i2").tobytes()


class SpotifySpeaker:
    def __init__(self, settings, hub, music):
        self.settings = settings
        self.hub = hub
        self.music = music  # the folder player: one stops when the other starts
        self.control = None  # spotify.Spotify: Spotify's controls (what plays, pause, resume)
        self.server = None
        self.error = ""
        self.connected = False  # the helper is tapping Spotify and talking to us
        self.in_rate, self.channels = 48000, 2
        self.last_sound = 0.0  # when Spotify's sound was last heard
        self.paused_for_talk = False  # Buddy paused Spotify to speak: carry on afterwards
        self.stopped_at = -1e9  # when they last said stop/off: Buddy never starts Spotify again by itself after that
        self.paused_at = 0.0  # when Buddy last paused it to speak
        self.playing = False
        self.rate = 0
        self.bytes_in = self.bytes_out = 0
        self.track = ""
        self._name = ""
        self._building: asyncio.Task | None = None

    # ---------- state ----------
    @property
    def name(self) -> str:
        """This Mac's Spotify device, as Spotify lists it."""
        if not self._name:
            self._name = computer_name()
        return self._name

    @property
    def app(self) -> Path:
        return self.settings.data_dir / "audiotap" / f"{APP_NAME}.app"

    @property
    def exe(self) -> Path:
        return self.app / "Contents" / "MacOS" / "buddy-audio"

    @property
    def binary(self) -> str:
        return str(self.exe) if self.exe.exists() else ""

    @property
    def signed_in(self) -> bool:
        """The Spotify app is installed on the Mac (you're signed in there)."""
        return SPOTIFY_APP.exists()

    @property
    def running(self) -> bool:
        return self.connected

    @property
    def ready(self) -> bool:
        return bool(self.settings.get("spotify_speaker", True) and self.signed_in)

    @property
    def active(self) -> bool:
        """Spotify is playing through Buddy (or paused just while Buddy talks)."""
        return self.connected and (self.paused_for_talk or time.monotonic() - self.last_sound < GAP_S + 0.5)

    def heard_within(self, seconds: float) -> bool:
        """Spotify's sound reached Buddy in the last few seconds."""
        return self.last_sound > 0 and time.monotonic() - self.last_sound < seconds

    def status(self) -> dict:
        return {"enabled": bool(self.settings.get("spotify_speaker", True)), "installed": bool(self.binary),
                "signed_in": self.signed_in, "running": self.running, "name": self.name, "active": self.active,
                "playing": self.playing, "now": self.track if self.active else "", "error": self.error,
                "rate": self.rate, "kb_in": self.bytes_in // 1024, "kb_out": self.bytes_out // 1024,
                "controls": bool(self.control and self.control.connected)}

    def now_playing(self) -> str:
        return f"This is {self.track}, on Spotify." if self.track else "Something on Spotify."

    # ---------- starting ----------
    async def start(self) -> None:
        if not self.settings.get("spotify_speaker", True):
            return
        if self.server is None:
            try:
                self.server = await asyncio.start_server(self._connection, "127.0.0.1", TAP_PORT)
            except OSError as e:
                self.error = f"couldn't listen for Spotify's sound: {e}"
                log.warning("spotify: %s", self.error)
                return
        if self.signed_in and self._building is None:
            self._building = asyncio.create_task(self._build_and_launch())

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            self.server = None
        if self._building:
            self._building.cancel()
            self._building = None

    async def _build_and_launch(self) -> None:
        try:
            await asyncio.to_thread(build_helper, self.app)
            await asyncio.to_thread(launch_helper, self.app)
        except Exception as e:  # noqa: BLE001 - Spotify through the radio is optional: say why, carry on
            self.error = f"couldn't set up Buddy Audio: {e}"[:300]
            log.warning("spotify: %s", self.error)
        finally:
            self._building = None

    async def ensure(self, wait_s: float = 8.0) -> bool:
        """Before Spotify plays: the helper is tapping (so nothing comes out of the Mac's speakers)."""
        if not self.connected:
            if self._building is None and self.signed_in:
                self._building = asyncio.create_task(self._build_and_launch())
            end = time.monotonic() + wait_s
            while not self.connected and time.monotonic() < end:
                await asyncio.sleep(0.2)
        return self.connected

    def pause(self) -> None:
        """"Stop" / "off" / "pause" while Spotify plays through Buddy."""
        self.stopped_at = time.monotonic()  # even if it looks quiet: whatever arrives next mustn't restart it
        if not self.active:
            return
        self.paused_for_talk, self.last_sound, self.playing = False, 0.0, False
        self._spawn(self._control("pause"))

    def _spawn(self, coro) -> None:
        try:
            asyncio.get_running_loop().create_task(coro)
        except RuntimeError:  # no event loop (only in tests)
            coro.close()

    async def _control(self, what: str) -> None:
        ctl = self.control
        if ctl is None or not ctl.connected:
            return
        try:
            if what == "pause":
                await ctl.pause()
            else:
                await ctl.resume()
        except Exception as e:  # noqa: BLE001 - Spotify not answering: nothing to do but log it
            log.info("spotify: couldn't %s: %s", what, e)

    # ---------- the sound, from the helper ----------
    def _targets(self) -> list:
        from .music import _free
        calls = getattr(self.hub, "calls", None)
        if getattr(calls, "current", None):
            return []
        return [s for s in self.hub.sessions.values() if s.role == "device" and _free(s, True)]

    async def _connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = json.loads((await asyncio.wait_for(reader.readline(), 5)).decode() or "{}")
            self.in_rate, self.channels = int(head.get("rate") or 48000), int(head.get("channels") or 2)
        except (asyncio.TimeoutError, ValueError, UnicodeDecodeError):
            writer.close()
            return
        log.info("spotify: Buddy Audio is tapping the Spotify app (%d Hz)", self.in_rate)
        self.connected, self.error = True, ""
        try:
            await self._pump(reader)
        finally:
            self.connected, self.playing = False, False
            writer.close()

    async def _pump(self, reader: asyncio.StreamReader) -> None:
        from .music import DUCK, _fw, _level
        piece = int(self.in_rate / 20) * self.channels * 4  # 50 ms
        stream = None
        while True:
            try:  # the tap only sends while Spotify makes sound: no data for a moment means it's quiet
                raw = await asyncio.wait_for(reader.readexactly(piece), TICK_S)
            except asyncio.TimeoutError:
                raw = b""
            except (asyncio.IncompleteReadError, ConnectionError):
                if stream:
                    await self._end(stream)
                return
            self.bytes_in += len(raw)
            mono = Resampler.mono(stream["rs"] if stream else Resampler(self.in_rate, 32000, self.channels), raw)
            now = time.monotonic()
            loud = bool(mono.size) and float(np.sqrt(np.mean(mono * mono))) > SILENT
            if not raw and stream is not None and now - self.last_sound <= GAP_S:
                continue  # a short gap (between songs, a hiccup): the stream stays open
            if loud:
                if now - self.last_sound > GAP_S + 0.5:
                    self.music.last_source = "spotify"
                    if self.music.folder_active:
                        self.music.paused = True  # Spotify started: the folder stops, not both at once
                self.last_sound = now
            targets = self._targets()
            if not targets:
                if stream:
                    await self._end(stream, drop=True)
                    stream, self.playing = None, False
                units = [s for s in self.hub.sessions.values() if s.role == "device"]
                # Sound still arriving just after "off" is the tail of the song, not music to wait out
                # (20 Dec 2026: "off" paused it, then Buddy took that tail as "paused for me" and restarted it).
                if units and loud and not self.paused_for_talk and now - self.stopped_at > STOP_HOLD_S:
                    self.paused_for_talk, self.paused_at = True, now  # Buddy's speaking: Spotify waits, then carries on
                    self._spawn(self._control("pause"))
                continue
            if self.paused_for_talk:
                self.paused_for_talk = False
                if self.stopped_at < self.paused_at:  # never after they said stop/off
                    self._spawn(self._control("resume"))
            if stream and {s.id for s in stream["to"]} != {s.id for s in targets}:
                await self._end(stream)
                stream = None
            if not loud and (stream is None or now - self.last_sound > GAP_S):
                if stream:  # paused (or a long gap): the stream ends
                    await self._end(stream)
                    stream, self.playing = None, False
                continue
            if stream is None:
                rate = 32000 if all(_fw(s) >= (1, 2) for s in targets) else 16000
                stream = await self._begin(targets, rate)
            gain = (int(self.settings["music_volume"]) / 100) ** 2 * (DUCK if _level(targets) < 1 else 1.0)
            pcm = stream["rs"].process(mono, gain)
            if not stream["started"]:
                stream["pre"] += pcm
                if len(stream["pre"]) < PREROLL_S * stream["rate"] * 2:
                    continue
                pcm, stream["pre"], stream["started"] = stream["pre"], b"", True
            for s in stream["to"]:
                for i in range(0, len(pcm), 3200):
                    await s.send_audio(stream["seq"][s.id], pcm[i:i + 3200])
            stream["sent"] += len(pcm)
            self.bytes_out += len(pcm)
            self.playing = True

    async def _begin(self, sessions, rate: int) -> dict:
        seqs = {}
        for s in sessions:
            s.seq = (s.seq + 1) % 256
            seqs[s.id] = s.seq
            await s.send_json({"type": "audio_start", "seq": s.seq, "rate": rate, "text": "", "music": True})
        self.rate = rate
        return {"to": sessions, "seq": seqs, "sent": 0, "rate": rate, "pre": b"", "started": False,
                "rs": Resampler(self.in_rate, rate, self.channels)}

    async def _end(self, stream: dict, drop: bool = False) -> None:
        from .music import deep_buffer
        for s in stream["to"]:
            try:
                if drop and deep_buffer(s):
                    await s.send_json({"type": "stop_audio", "seq": stream["seq"][s.id]})
                await s.send_json({"type": "audio_end", "seq": stream["seq"][s.id], "bytes": stream["sent"]})
            except Exception:  # noqa: BLE001 - a board that's gone
                pass


# ---------- building and starting the helper (on the Mac, once) ----------
def build_helper(app: Path) -> None:
    _build(app)


def _build(app: Path) -> None:
    """Compile tools/audiotap.swift into "Buddy Audio.app" (only when the source changed: a rebuild means macOS asks
    for the permission again)."""
    exe = app / "Contents" / "MacOS" / "buddy-audio"
    digest = hashlib.sha256(SOURCE.read_bytes() + INFO_PLIST.encode()).hexdigest()
    stamp = app / "Contents" / "source.sha256"
    if exe.exists() and stamp.exists() and stamp.read_text().strip() == digest:
        return
    exe.parent.mkdir(parents=True, exist_ok=True)
    sdk = subprocess.run(["xcrun", "--sdk", "macosx", "--show-sdk-path"], capture_output=True, text=True,
                         timeout=60).stdout.strip()
    # The SDK is named outright: a stray /usr/local/include/Block.h (from xz) breaks the default header search.
    r = subprocess.run(["xcrun", "--sdk", "macosx", "swiftc", "-O", "-sdk", sdk, "-o", str(exe), str(SOURCE)],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        errors = [ln for ln in r.stderr.splitlines() if "error:" in ln][:3]
        raise RuntimeError("Swift build failed: " + (" | ".join(errors) or r.stderr[-300:]))
    (app / "Contents" / "Info.plist").write_text(INFO_PLIST)
    subprocess.run(["codesign", "--force", "--sign", "-", str(app)], capture_output=True, timeout=60)
    stamp.write_text(digest)
    log.info("spotify: built %s", app)


def helper_running() -> bool:
    return subprocess.run(["pgrep", "-f", f"{APP_NAME}.app/Contents/MacOS/buddy-audio"],
                          capture_output=True, timeout=10).returncode == 0


def launch_helper(app: Path) -> None:
    """Started with `open`, so macOS asks about "Buddy Audio" itself (not Python) and remembers the answer."""
    if helper_running():
        return
    subprocess.run(["open", "-g", "-j", str(app), "--args", "--port", str(TAP_PORT)], capture_output=True, timeout=30)
