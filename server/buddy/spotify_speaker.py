"""Spotify through Buddy's own speaker (the radio), as a Spotify Connect speaker called "Buddy" (back, Dec 2026).

librespot (free, open source, installed with Homebrew) runs on the Mac and shows up in the Spotify app (phone or Mac)
as a speaker called "Buddy". Whatever you play on it comes out of librespot as raw sound; this turns it into the desk
unit's format and streams it to the board, which plays it on the radio, the same way as the music folder.

It works like the folder music: it dips while you talk to Buddy, stops while Buddy speaks or an alarm rings (librespot
simply waits: nothing is read from it), and "stop", "off" and "pause" stop it. Stopping uses Spotify itself when Buddy
is signed in to Spotify's controls (spotify.py); otherwise the speaker is restarted, which leaves Spotify paused.

Needs Spotify Premium. librespot isn't made by Spotify (it's technically outside Spotify's terms). It only starts once
its sign-in is saved (data/librespot/credentials.json): it never opens a login page by itself (Nov 2026: a Spotify
"authorise an app on localhost" page kept popping up). Costs: no board memory or CPU (the board just gets music, as
for the folder); on the Mac, librespot uses about 30 MB and a little CPU while playing.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import os
import re
import shutil
import time

import numpy as np

log = logging.getLogger("buddy.spotify")

IN_RATE = 44100  # librespot's pipe output: 44.1 kHz, stereo, 16-bit
IN_CHUNK = IN_RATE * 4 // 20  # 50 ms
SEARCH_PATHS = ("/opt/homebrew/bin/librespot", "/usr/local/bin/librespot")
LEAD_S = 0.8  # kept this far ahead of the board (enough for Wi-Fi hiccups, short enough to stop quickly)
GAP_S = 0.6  # no sound from Spotify for this long: it's paused or between songs, so the stream ends


def find_librespot() -> str | None:
    return shutil.which("librespot") or next((p for p in SEARCH_PATHS if os.path.exists(p)), None)


class Resampler:
    """44.1 kHz stereo -> mono at the board's rate (soxr, high quality and streaming; a plain one if it's missing)."""

    def __init__(self, out_rate: int):
        self.out_rate = out_rate
        self.stream = None
        try:
            import soxr
            self.stream = soxr.ResampleStream(IN_RATE, out_rate, 1, dtype="float32", quality="HQ")
        except Exception:  # noqa: BLE001
            self.pos, self.last = 0.0, 0.0

    def process(self, pcm: bytes) -> bytes:
        x = np.frombuffer(pcm[: len(pcm) - len(pcm) % 4], dtype="<i2").astype(np.float32)
        mono = (x[0::2] + x[1::2]) * 0.5 / 32768.0
        if self.stream is not None:
            y = self.stream.resample_chunk(mono)
        else:
            step = IN_RATE / self.out_rate
            src = np.concatenate([[self.last], mono])
            idx = np.arange(self.pos, len(src) - 1, step)
            y = np.interp(idx, np.arange(len(src)), src) if len(idx) else np.zeros(0, np.float32)
            self.pos = (idx[-1] + step - (len(src) - 1)) if len(idx) else self.pos - (len(src) - 1)
            self.last = src[-1]
        return (np.clip(y, -1.0, 1.0) * 32000).astype("<i2").tobytes()


class SpotifySpeaker:
    def __init__(self, settings, hub, music):
        self.settings = settings
        self.hub = hub
        self.music = music  # the folder player: one stops when the other starts
        self.proc: asyncio.subprocess.Process | None = None
        self.task: asyncio.Task | None = None
        self.err_task: asyncio.Task | None = None
        self.binary = find_librespot()
        self.error = ""
        self.track = ""  # what Spotify is playing, from librespot's own log ("Loading <...>")
        self.last_sound = 0.0  # when sound last came from Spotify
        self.holding = False  # Spotify was playing when Buddy started talking: it's waiting, not stopped
        self.playing = False
        self.rate = 0
        self.bytes_in = self.bytes_out = 0
        self.log_tail: collections.deque = collections.deque(maxlen=8)
        self.control = None  # spotify.SpotifyControl, when signed in to Spotify's controls

    # ---------- state ----------
    @property
    def name(self) -> str:
        return (self.settings.get("spotify_speaker_name") or self.settings["assistant_name"] or "Buddy").strip()

    @property
    def cache(self):
        return self.settings.data_dir / "librespot"

    @property
    def signed_in(self) -> bool:
        return (self.cache / "credentials.json").exists()

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    @property
    def active(self) -> bool:
        """Spotify is playing through Buddy (or waiting while Buddy talks)."""
        return self.running and (self.holding or time.monotonic() - self.last_sound < GAP_S + 0.6)

    def status(self) -> dict:
        return {"enabled": bool(self.settings.get("spotify_speaker", True)), "installed": bool(self.binary),
                "signed_in": self.signed_in, "running": self.running, "name": self.name, "active": self.active,
                "playing": self.playing, "now": self.track if self.active else "", "error": self.error,
                "rate": self.rate, "kb_in": self.bytes_in // 1024, "kb_out": self.bytes_out // 1024,
                "controls": bool(self.control and self.control.connected), "log": list(self.log_tail)[-4:]}

    def now_playing(self) -> str:
        return f"This is {self.track}, on Spotify." if self.track else "Something on Spotify."

    # ---------- starting and stopping ----------
    async def start(self) -> None:
        if not self.settings.get("spotify_speaker", True) or self.running:
            return
        self.binary = find_librespot()
        if not self.binary:
            self.error = "librespot isn't installed (brew install librespot)."
            return
        if not self.signed_in:
            self.error = "the speaker isn't signed in to Spotify yet"
            log.info("spotify: %s; not starting it", self.error)
            return
        self.cache.mkdir(parents=True, exist_ok=True)
        args = [self.binary, "--name", self.name, "--backend", "pipe", "--format", "S16", "--bitrate", "320",
                "--device-type", "speaker", "--initial-volume", "80", "--enable-volume-normalisation",
                "--cache", str(self.cache), "--disable-audio-cache"]
        try:
            self.proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                             stderr=asyncio.subprocess.PIPE)
        except OSError as e:
            self.error = f"couldn't start librespot: {e}"
            log.warning("spotify: %s", self.error)
            return
        self.error = ""
        log.info("spotify: %s is a Spotify speaker", self.name)
        self.task = asyncio.create_task(self._pump())
        self.err_task = asyncio.create_task(self._read_log())

    async def stop(self) -> None:
        for t in (self.task, self.err_task):
            if t:
                t.cancel()
        self.task = self.err_task = None
        if self.running:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except asyncio.TimeoutError:
                self.proc.kill()
        self.proc = None
        self.playing = self.holding = False
        self.last_sound = 0.0

    def pause(self) -> None:
        """"Stop" / "off" / "pause" while Spotify plays through Buddy."""
        if not self.active:
            return
        self.holding, self.last_sound, self.playing = False, 0.0, False
        try:
            asyncio.get_running_loop().create_task(self._pause())
        except RuntimeError:  # no event loop (only in tests): nothing is playing anyway
            pass

    async def _pause(self) -> None:
        if self.control is not None and self.control.connected:
            try:
                await self.control.pause()  # Spotify shows it paused, ready to carry on
                return
            except Exception as e:  # noqa: BLE001 - Spotify not answering: stop it here instead
                log.info("spotify: couldn't pause through Spotify: %s", e)
        # Not signed in to Spotify's controls: restarting the speaker leaves Spotify paused on it.
        await self._restart()

    async def _restart(self) -> None:
        await self.stop()
        await self.start()

    # ---------- librespot's log: what's playing ----------
    async def _read_log(self) -> None:
        assert self.proc and self.proc.stderr
        async for line in self.proc.stderr:
            text = line.decode(errors="ignore").strip()
            if not text:
                continue
            self.log_tail.append(text[-200:])
            m = re.search(r"Loading <(.+?)> with Spotify URI", text)
            if m:
                self.track = m.group(1)
                log.info("spotify: playing %s", self.track)
            elif re.search(r"\b(ERROR|WARN)\b", text):
                log.info("librespot: %s", text[:240])

    # ---------- the sound ----------
    def _targets(self) -> list:
        from .music import _free
        calls = getattr(self.hub, "calls", None)
        if getattr(calls, "current", None):
            return []
        devices = [s for s in self.hub.sessions.values() if s.role == "device"]
        return [s for s in devices if _free(s, True)]

    async def _pump(self) -> None:
        """Read Spotify's sound at the board's pace and send it on. While Buddy talks nothing is read, so Spotify
        waits (and carries on afterwards); a gap means it's paused, so the stream ends."""
        from .music import DUCK, _fw, _level
        assert self.proc and self.proc.stdout
        out = self.proc.stdout
        stream = None
        held = b""
        while True:
            try:
                targets = self._targets()
                if stream and (not targets or {s.id for s in stream["to"]} != {s.id for s in targets}):
                    await self._end(stream, drop=True)
                    stream, self.playing = None, False
                if not targets:
                    units = [x for x in self.hub.sessions.values() if x.role == "device"]
                    # Buddy's talking: Spotify waits and carries on after. No desk unit at all: it isn't "on".
                    self.holding = bool(units) and (time.monotonic() - self.last_sound < GAP_S + 0.6 or self.holding)
                    await asyncio.sleep(0.1)  # Buddy's talking (or no desk unit): Spotify waits
                    continue
                if held:  # read just as Buddy started talking: it goes first, now it's quiet again
                    data, held = held, b""
                else:
                    try:
                        data = await asyncio.wait_for(out.read(IN_CHUNK), timeout=GAP_S)
                    except asyncio.TimeoutError:
                        data = None
                    if data and not self._targets():
                        held = data  # Buddy started talking while this was being read: keep it for after
                        continue
                if data == b"":  # librespot stopped
                    self.error, self.playing, self.holding = "librespot stopped", False, False
                    log.warning("spotify: librespot stopped")
                    if stream:
                        await self._end(stream)
                    return
                if data is None:  # paused, or between songs
                    self.holding = False
                    if stream:
                        await self._end(stream)
                        stream, self.playing = None, False
                    continue
                self.bytes_in += len(data)
                self.holding = False
                if time.monotonic() - self.last_sound > GAP_S + 0.6 and self.music.folder_active:
                    self.music.paused = True  # Spotify started: the folder music stops, not both at once
                if time.monotonic() - self.last_sound > GAP_S + 0.6:
                    self.music.last_source = "spotify"
                self.last_sound = time.monotonic()
                if stream is None:
                    rate = 32000 if all(_fw(s) >= (1, 2) for s in targets) else 16000
                    stream = await self._begin(targets, rate)
                pcm = stream["rs"].process(data)
                if not pcm:
                    continue
                level = _level(targets)
                gain = (int(self.settings["music_volume"]) / 100) ** 2 * (DUCK if level < 1 else 1.0)
                if gain < 0.999:
                    pcm = (np.frombuffer(pcm, "<i2") * gain).astype("<i2").tobytes()
                per_s = stream["rate"] * 2
                ahead = stream["sent"] / per_s - (time.monotonic() - stream["from"])
                if ahead < 0:
                    stream["from"] -= ahead
                elif ahead > LEAD_S:
                    await asyncio.sleep(ahead - LEAD_S)
                for s in stream["to"]:
                    for i in range(0, len(pcm), 3200):
                        await s.send_audio(stream["seq"][s.id], pcm[i:i + 3200])
                stream["sent"] += len(pcm)
                self.bytes_out += len(pcm)
                self.playing = True
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - a board that vanished mustn't end Spotify
                log.warning("spotify: sound problem: %s", e, exc_info=True)
                stream, self.playing = None, False
                await asyncio.sleep(0.2)

    async def _begin(self, sessions, rate: int) -> dict:
        seqs = {}
        for s in sessions:
            s.seq = (s.seq + 1) % 256
            seqs[s.id] = s.seq
            await s.send_json({"type": "audio_start", "seq": s.seq, "rate": rate, "text": "", "music": True})
        self.rate = rate
        return {"to": sessions, "seq": seqs, "from": time.monotonic(), "sent": 0, "rate": rate, "rs": Resampler(rate)}

    async def _end(self, stream: dict, drop: bool = False) -> None:
        from .music import deep_buffer
        for s in stream["to"]:
            try:
                if drop and deep_buffer(s):
                    await s.send_json({"type": "stop_audio", "seq": stream["seq"][s.id]})
                await s.send_json({"type": "audio_end", "seq": stream["seq"][s.id], "bytes": stream["sent"]})
            except Exception:  # noqa: BLE001 - a board that's gone
                pass
