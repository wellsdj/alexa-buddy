"""Spotify through Buddy's own speaker (the radio), using the real Spotify app on the Mac (Dec 2026).

Why not librespot any more: since 6 Dec 2026 Spotify refuses song keys to librespot for newer accounts (theirs among
them: every track failed with "audio key error"; librespot issue #1649, no fix). So the official Spotify app plays,
and "Buddy Audio" (tools/audiotap.swift, a tiny helper built here with swiftc) takes the Spotify app's sound with
macOS's own process tap, muted on the Mac, and hands it to Buddy on 127.0.0.1:8771. This streams it to the desk unit,
the same way as the folder music. spotify.py tells the Spotify app what to play (Spotify's Web API, on this Mac's
Spotify device).

Duck, don't pause (Plan S, Dec 2026): Spotify keeps playing in its app the whole time. While you talk to Buddy the music
slides down to 15% (150 ms) and back up (400 ms). While Buddy speaks (or an alarm rings, or a call) the board is playing
that sound, and it can only play one thing at a time, so the music just isn't sent for those moments; it fades back in
after. Pausing and resuming through the Web API for every reply was behind the "off came back on" bugs. Only "stop",
"off" and "pause" really pause Spotify, and then it stays paused.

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
START_S = 12.0  # a song asked for this recently may not have made a sound yet
BETWEEN_S = 6.0  # quiet for less than this is a gap between songs, not stopped
STOP_HOLD_S = 3.0  # after stop/off, sound still arriving is the song's tail: not music (it never makes Spotify "on")
DUCK_TO = 0.10  # (music.DUCK is the same number) while they talk to Buddy the music sits at this much of its level...
DOWN_S = 0.15  # ...reached over this long
UP_S = 0.4  # and comes back up over this long (also from silence, after Buddy's own voice)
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


class Ducker:
    """Where the music's duck has got to (1 = its own level). Slides to what's wanted in a straight line: down fast,
    up gently, so the music never clicks."""

    def __init__(self, level: float = 1.0):
        self.level = level

    def advance(self, want: float, seconds: float) -> tuple[float, float]:
        """Move towards `want` for `seconds` of sound. Returns (level at the start, level at the end)."""
        start = self.level
        if want < start:
            self.level = max(want, start - (1.0 - DUCK_TO) / DOWN_S * seconds)
        else:
            self.level = min(want, start + (1.0 - DUCK_TO) / UP_S * seconds)
        return start, self.level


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

    def process(self, mono: np.ndarray, gain: float | tuple[float, float] = 1.0) -> bytes:
        """Resample a piece of mono sound. `gain` is one level, or (from, to): a slide across the piece."""
        if self.stream is not None:
            y = self.stream.resample_chunk(mono)
        else:
            step = self.in_rate / self.out_rate
            src = np.concatenate([[self.last], mono])
            idx = np.arange(self.pos, len(src) - 1, step)
            y = np.interp(idx, np.arange(len(src)), src) if len(idx) else np.zeros(0, np.float32)
            self.pos = (idx[-1] + step - (len(src) - 1)) if len(idx) else self.pos - (len(src) - 1)
            self.last = src[-1]
        if isinstance(gain, tuple) and gain[0] != gain[1] and len(y):
            gain = np.linspace(gain[0], gain[1], len(y), dtype=np.float32)
        elif isinstance(gain, tuple):
            gain = gain[1]
        return (np.clip(y * gain, -1.0, 1.0) * 32000).astype("<i2").tobytes()


class SpotifySpeaker:
    def __init__(self, settings, hub, music):
        self.settings = settings
        self.hub = hub
        self.music = music  # the folder player: one stops when the other starts
        self.control = None  # spotify.Spotify: Spotify's controls (what plays, pause, resume)
        self.state = music.state  # the one record of what's playing (nowplaying.py)
        self.server = None
        self.error = ""
        self.in_rate, self.channels = 48000, 2
        self._started_at = -1e9  # when music was last asked for (its sound takes a second or two to arrive)
        self._unheeded = 0  # "off" was said and the sound hasn't stopped once since: how many times it's been asked again
        self._cut = False  # "off": the sound already waiting on the board goes too
        self.playing = False
        self.rate = 0
        self.bytes_in = self.bytes_out = 0
        self._name = ""
        self._building: asyncio.Task | None = None

    # ---------- state (kept in the one record: nowplaying.py) ----------
    @property
    def connected(self) -> bool:
        """The helper is tapping Spotify and talking to us."""
        return self.state.spotify_connected

    @connected.setter
    def connected(self, value: bool) -> None:
        self.state.spotify_connected = bool(value)

    @property
    def last_sound(self) -> float:
        """When Spotify's sound was last heard."""
        return self.state.spotify_sound_at

    @last_sound.setter
    def last_sound(self, value: float) -> None:
        self.state.spotify_sound_at = value

    @property
    def stopped_at(self) -> float:
        """When Spotify was last cut ("off", or the folder taking over): sound just after is the song's tail."""
        return self.state.spotify_cut_at

    @stopped_at.setter
    def stopped_at(self, value: float) -> None:
        self.state.spotify_cut_at = value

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
        """Spotify is playing through Buddy (even while Buddy's voice has the speaker: it carries on underneath)."""
        return self.state.spotify_on

    @property
    def starting(self) -> bool:
        """Asked for a moment ago, its sound not here yet: "stop" means this too."""
        return time.monotonic() - self._started_at < START_S and self.state.paused_by != "user"

    def heard_within(self, seconds: float) -> bool:
        """Spotify's sound reached Buddy in the last few seconds."""
        return self.last_sound > 0 and time.monotonic() - self.last_sound < seconds

    def status(self) -> dict:
        return {"enabled": bool(self.settings.get("spotify_speaker", True)), "installed": bool(self.binary),
                "signed_in": self.signed_in, "running": self.running, "name": self.name, "active": self.active,
                "playing": self.playing, "now": self.state.spoken_item() if self.active else "", "error": self.error,
                "rate": self.rate, "kb_in": self.bytes_in // 1024, "kb_out": self.bytes_out // 1024,
                "controls": bool(self.control and self.control.connected)}

    def now_playing(self) -> str:
        return self.state.describe()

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

    def pause(self, by_user: bool = True) -> None:
        """"Stop" / "off" / "pause" while Spotify plays through Buddy (by_user=False: the music folder took over)."""
        # (the record's "off" below ends it at once). A song that's only just been asked for counts, or is between two
        # songs: before 22 Dec 2026 "stop" said right after "play X" did nothing, and the song began anyway.
        was_on = self.active or self.starting or (self.connected and self.state.source == "spotify"
                                                  and self.heard_within(BETWEEN_S))
        self._started_at = -1e9
        if by_user:
            self.state.user_stopped()
        self.stopped_at = time.monotonic()  # even if it looks quiet: whatever arrives next mustn't restart it
        if not was_on:
            return
        self.last_sound, self.playing, self._cut = 0.0, False, True
        self._unheeded = 1
        self._spawn(self._control("pause"))

    def note_start(self) -> None:
        """They asked for music: an explicit start ends the hold after "off" at once."""
        self.stopped_at, self._started_at, self._unheeded = -1e9, time.monotonic(), 0
        self.state.started("spotify")

    def _spawn(self, coro) -> None:
        try:
            asyncio.get_running_loop().create_task(coro)
        except RuntimeError:  # no event loop (only in tests)
            coro.close()

    async def _control(self, what: str) -> None:
        ctl = self.control
        if ctl is None or not ctl.connected:
            return
        for attempt in range(2):
            try:
                await (ctl.pause() if what == "pause" else ctl.resume())
                return
            except Exception as e:  # noqa: BLE001 - Spotify not answering: once more, then the sound itself is watched
                log.info("spotify: couldn't %s: %s", what, e)
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    if what == "pause" and not self._unheeded:
                        return  # they've asked for music again since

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
        from .music import _fw, _level
        piece = int(self.in_rate / 20) * self.channels * 4  # 50 ms
        stream = None
        duck = Ducker(0.0)  # starts from silence: music always fades in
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
            # Sound still arriving just after "off" is the song's tail, not music (20 Dec 2026: it was taken for
            # "paused for Buddy" and Spotify was started again).
            rms = float(np.sqrt(np.mean(mono * mono))) if mono.size else 0.0
            loud = rms > SILENT and now - self.stopped_at > STOP_HOLD_S
            if self._unheeded:
                if rms <= SILENT:
                    self._unheeded = 0  # it stopped: any sound from here on is music somebody started
                elif loud:  # 3 seconds after "off" and it never paused: ask again rather than let it carry on
                    loud = self._unheeded > 3
                    if loud:
                        self._unheeded = 0
                    else:
                        self._unheeded += 1
                        self.stopped_at = now
                        self._spawn(self._control("pause"))
            if self._cut:  # "off": what the board still holds goes too
                self._cut = False
                if stream:
                    await self._end(stream, drop=True)
                    stream, self.playing = None, False
            if not raw and stream is not None and now - self.last_sound <= GAP_S:
                continue  # a short gap (between songs, a hiccup): the stream stays open
            if loud:
                if now - self.last_sound > GAP_S + 0.5:
                    self.music.last_source = "spotify"
                    if self.music.folder_active:
                        self.music.paused = True  # Spotify started: the folder stops, not both at once
                    refresh = getattr(self.control, "refresh_now", None)
                    if refresh is not None:
                        self._spawn(refresh())  # Spotify's own name for what just started goes in the record
                self.state.spotify_sound(20 * float(np.log10(max(rms, 1e-6))))
            targets = self._targets()
            if not targets:
                # Buddy's voice (or an alarm, or a call) has the speaker: Spotify carries on in its app, nothing is
                # sent for now, and the music fades back in afterwards. Never paused for this.
                if stream:
                    await self._end(stream, drop=True)
                    stream, self.playing = None, False
                continue
            if stream and {s.id for s in stream["to"]} != {s.id for s in targets}:
                await self._end(stream)
                stream = None
            if not loud and (stream is None or now - self.last_sound > GAP_S):
                if stream:  # paused (or a long gap): the stream ends
                    await self._end(stream)
                    stream, self.playing = None, False
                continue
            if stream is None:
                late = getattr(self.control, "rewind_if_late", None)
                if late is not None and getattr(self.control, "start_over_at", 0.0):
                    self._spawn(late())  # the start was lost under Buddy's voice: play the song from its beginning
                rate = 32000 if all(_fw(s) >= (1, 2) for s in targets) else 16000
                stream = await self._begin(targets, rate)
                duck.level = 0.0
            want = _level(targets)  # they're talking to Buddy: the music sits low (1.0 otherwise)
            now_gain, to_gain = duck.advance(want, mono.size / self.in_rate)
            volume = (int(self.settings["music_volume"]) / 100) ** 2
            pcm = stream["rs"].process(mono, (now_gain * volume, to_gain * volume))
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
