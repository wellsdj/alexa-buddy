"""Text-to-speech. ElevenLabs first, a free offline Piper voice when ElevenLabs is missing,
out of credits or down, and the browser's own voice as a last resort for the web UI.

Everything is produced as 16 kHz mono int16 PCM so the ESP32 can play it directly.
"""
from __future__ import annotations

import asyncio
import collections
import contextvars
import hashlib
import re
import logging
import time
from pathlib import Path
from typing import AsyncIterator

import httpx
import numpy as np

from .audio import resample
from . import credits
from .config import Settings

log = logging.getLogger("buddy.tts")
ELEVEN_BASE = "https://api.elevenlabs.io/v1"

# "Say that slower" (Plan S): one reply is said at this fraction of the usual speed. A context variable, so only the
# words spoken inside that reply are affected (asyncio.to_thread and tasks started inside it carry it along).
SPEED_FACTOR: contextvars.ContextVar[float] = contextvars.ContextVar("buddy_voice_speed_factor", default=1.0)
SLOWER = 0.8
SLOWEST = 0.7  # the slowest ElevenLabs allows


def voice_speed(settings) -> float:
    """How fast to speak: the voice speed setting, times a one-off "slower" if this reply asked for it."""
    base = float(settings["voice_speed"]) or 1.0
    factor = SPEED_FACTOR.get()
    return base if factor == 1.0 else max(SLOWEST, round(base * factor, 3))


class TTSUnavailable(Exception):
    pass


class ElevenLabsTTS:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0))
        self.blocked_until = 0.0
        self.last_error = ""
        self.quota: dict | None = None

    @property
    def available(self) -> bool:
        return (bool(self.settings.secret("ELEVENLABS_API_KEY")) and time.time() >= self.blocked_until
                and not credits.get(self.settings).over())

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        key = self.settings.secret("ELEVENLABS_API_KEY")
        if not key:
            raise TTSUnavailable("no ElevenLabs key")
        voice = self.settings["elevenlabs_voice_id"]
        body = {
            "text": text,
            "model_id": self.settings["elevenlabs_model"],
            "voice_settings": {
                "stability": 0.45,
                "similarity_boost": 0.8,
                "style": 0.0,
                "use_speaker_boost": True,
                "speed": voice_speed(self.settings),
            },
        }
        url = f"{ELEVEN_BASE}/text-to-speech/{voice}/stream"
        async with self.client.stream(
            "POST", url, params={"output_format": "pcm_16000"},
            headers={"xi-api-key": key, "Accept": "audio/pcm"}, json=body,
        ) as r:
            if r.status_code != 200:
                detail = (await r.aread()).decode(errors="ignore")[:300]
                self.last_error = f"{r.status_code}: {detail}"
                if r.status_code in (401, 402) or "quota" in detail.lower():
                    # Out of credits or bad key: stop trying for an hour, Piper takes over.
                    self.blocked_until = time.time() + 3600
                elif r.status_code == 429:
                    self.blocked_until = time.time() + 20
                raise TTSUnavailable(f"ElevenLabs {self.last_error}")
            credits.get(self.settings).add(len(text))
            carry = b""
            async for chunk in r.aiter_bytes():
                data = carry + chunk
                cut = len(data) - (len(data) % 2)
                carry = data[cut:]
                if cut:
                    yield data[:cut]

    async def refresh_quota(self) -> dict | None:
        key = self.settings.secret("ELEVENLABS_API_KEY")
        if not key:
            self.quota = None
            return None
        self.quota_status = None
        try:
            r = await self.client.get(f"{ELEVEN_BASE}/user/subscription", headers={"xi-api-key": key})
            self.quota_status = r.status_code
            if r.status_code == 200:
                j = r.json()
                self.quota = {
                    "used": j.get("character_count"),
                    "limit": j.get("character_limit"),
                    "resets": j.get("next_character_count_reset_unix"),
                    "tier": j.get("tier"),
                }
                credits.get(self.settings).set_account(self.quota["used"], self.quota["limit"], self.quota["resets"])
                if self.quota["used"] is not None and self.quota["limit"]:
                    if self.quota["used"] >= self.quota["limit"]:
                        self.blocked_until = time.time() + 3600
        except httpx.HTTPError as e:
            log.info("quota check failed: %s", e)
        return self.quota


class PiperTTS:
    """Offline fallback. Needs `pip install piper-tts` and a voice in data/voices/."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._voice = None
        self._voice_path: Path | None = None
        self.error = ""

    def _find_voice(self) -> Path | None:
        configured = self.settings["piper_voice"]
        if configured and Path(configured).exists():
            return Path(configured)
        voices = sorted((self.settings.data_dir / "voices").glob("*.onnx"))
        return voices[0] if voices else None

    @property
    def available(self) -> bool:
        try:
            import piper  # noqa: F401
        except ImportError:
            self.error = "piper-tts not installed"
            return False
        return self._find_voice() is not None

    def _load(self):
        path = self._find_voice()
        if path is None:
            raise TTSUnavailable("no Piper voice downloaded (run setup_models.py)")
        if self._voice is None or path != self._voice_path:
            from piper import PiperVoice
            self._voice = PiperVoice.load(str(path))
            self._voice_path = path
        return self._voice

    def synth_blocking(self, text: str) -> bytes:
        from piper.config import SynthesisConfig
        voice = self._load()
        speed = voice_speed(self.settings)
        cfg = SynthesisConfig(length_scale=1.0 / speed)
        parts = [chunk.audio_int16_array for chunk in voice.synthesize(text, syn_config=cfg)]
        if not parts:
            return b""
        pcm = np.concatenate(parts).astype(np.float64) * 0.7  # Piper peaks at full scale; ~-3 dB like ElevenLabs
        return resample(pcm, voice.config.sample_rate, 16000).tobytes()

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        pcm = await asyncio.to_thread(self.synth_blocking, text)
        for i in range(0, len(pcm), 6400):
            yield pcm[i:i + 6400]


class TTSRouter:
    """Picks an engine per utterance and caches short phrases to save ElevenLabs credits."""

    CACHE_MAX_CHARS = 60
    KEEP_DAYS = 21  # a recording not played for this long is thrown away (three weeks covers week A and week B)

    def __init__(self, settings: Settings, eleven: ElevenLabsTTS | None = None, piper: PiperTTS | None = None):
        self.settings = settings
        self.eleven = eleven or ElevenLabsTTS(settings)
        self.piper = piper or PiperTTS(settings)
        self.cache_dir = settings.data_dir / "tts_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.last_engine = ""
        self.first_byte_ms = 0
        self.keep: set[str] = set()  # long answers worth recording once: homework, the day's lessons
        self.recent: "collections.OrderedDict[str, tuple[float, bytes]]" = collections.OrderedDict()

    RECENT_S = 15 * 60  # "say that again" within this long replays the sound instead of paying again
    RECENT_MAX_BYTES = 6_000_000  # about three minutes of speech, in memory only

    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", re.sub(r"['\u2019]", "", text.lower())).strip()

    def remember(self, text: str, pcm: bytes) -> None:
        """Keep the sound of something just said, so saying it again is free."""
        key = self._norm(text)
        if not key or not pcm:
            return
        self.recent.pop(key, None)
        self.recent[key] = (time.time(), bytes(pcm))
        while len(self.recent) > 1 and sum(len(v[1]) for v in self.recent.values()) > self.RECENT_MAX_BYTES:
            self.recent.popitem(last=False)

    def _recent(self, text: str) -> bytes | None:
        hit = self.recent.get(self._norm(text))
        if hit and time.time() - hit[0] <= self.RECENT_S:
            return hit[1]
        return None

    def record_once(self, text: str) -> None:
        """Save the recording of these words the first time they're said, and play it back after that."""
        self.keep.add(text.strip())

    def _kept_path(self, text: str) -> Path:
        return self.cache_dir / ("kept-" + self._cache_path(text, "elevenlabs").name)

    def _tidy_kept(self) -> None:
        for p in self.cache_dir.glob("kept-*.pcm"):
            if time.time() - p.stat().st_mtime > self.KEEP_DAYS * 86400:
                p.unlink(missing_ok=True)

    def _engines(self) -> list:
        choice = self.settings["tts_engine"]
        if choice == "browser":
            return []
        if choice == "piper":
            return [self.piper]
        if choice == "elevenlabs":
            return [self.eleven, self.piper]
        return [self.eleven, self.piper]

    def _cache_path(self, text: str, engine: str) -> Path:
        voice = self.settings["elevenlabs_voice_id"]
        if engine == "piper":  # a new free voice (Alan -> Cori, 20 Dec 2026) mustn't replay the old one's recordings
            find = getattr(self.piper, "_find_voice", None)
            found = find() if find else None
            voice = found.name if found else ""
        key = f"{engine}|{voice}|{voice_speed(self.settings)}|{text}"
        return self.cache_dir / (hashlib.sha1(key.encode()).hexdigest() + ".pcm")

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        """Yields PCM chunks. Raises TTSUnavailable if no engine can speak."""
        text = text.strip()
        if not text:
            return
        kept = self._kept_path(text)
        if kept.exists() and self.settings["tts_engine"] in ("auto", "elevenlabs"):
            # Recorded already: free, and it still plays when the credits have run out.
            kept.touch()
            self.last_engine, self.first_byte_ms = "elevenlabs (recorded)", 0
            data = kept.read_bytes()
            for i in range(0, len(data), 6400):
                yield data[i:i + 6400]
            return
        slower = SPEED_FACTOR.get() != 1.0  # "say that slower" needs new sound: never the recording of the fast one
        replay = self._recent(text) if self.settings["tts_engine"] in ("auto", "elevenlabs") and not slower else None
        if replay:
            self.last_engine, self.first_byte_ms = "elevenlabs (just said)", 0
            for i in range(0, len(replay), 6400):
                yield replay[i:i + 6400]
            return
        errors = []
        t0 = time.monotonic()
        for engine in self._engines():
            name = "elevenlabs" if engine is self.eleven else "piper"
            if not engine.available:
                continue
            if engine is self.eleven and not credits.get(self.settings).allows(text):
                continue  # running low today: a long one goes in the free voice, the chat keeps Buddy's
            keep = text in self.keep and name == "elevenlabs"
            cacheable = keep or len(text) <= self.CACHE_MAX_CHARS
            remember = name == "elevenlabs" and not slower  # a repeat of this within a few minutes is free
            path = kept if keep else self._cache_path(text, name)
            if cacheable and path.exists():
                self.last_engine = name + " (cached)"
                self.first_byte_ms = 0
                data = path.read_bytes()
                for i in range(0, len(data), 6400):
                    yield data[i:i + 6400]
                return
            got_any = False
            collected = bytearray()
            try:
                async for chunk in engine.stream(text):
                    if not got_any:
                        self.first_byte_ms = int((time.monotonic() - t0) * 1000)
                        self.last_engine = name
                    got_any = True
                    if cacheable or remember:
                        collected += chunk
                    yield chunk
            except TTSUnavailable as e:
                errors.append(str(e))
                if got_any:
                    return
                continue
            except (httpx.HTTPError, OSError, RuntimeError) as e:
                errors.append(f"{name}: {e}")
                if got_any:
                    return
                continue
            if got_any:
                if remember and collected:
                    self.remember(text, bytes(collected))
                if cacheable and collected:
                    path.write_bytes(bytes(collected))
                    if keep:
                        self._tidy_kept()
                return
        raise TTSUnavailable("; ".join(errors) or "no voice engine available")

    def status(self) -> dict:
        return {
            "engine_setting": self.settings["tts_engine"],
            "elevenlabs": {
                "key": bool(self.settings.secret("ELEVENLABS_API_KEY")),
                "available": self.eleven.available,
                "last_error": self.eleven.last_error,
                "quota": self.eleven.quota,
            },
            "piper": {"available": self.piper.available, "error": self.piper.error},
            "credits_today": credits.get(self.settings).status(),
            "last_engine": self.last_engine,
        }


DEFAULT_VOICE = ("JBFqnCBsd6RMkjVDRZzb", "George")


def eleven_voice_name(settings: Settings) -> str:
    """The name of the ElevenLabs voice in use: from the user's saved voices, else George (the default)."""
    vid = settings["elevenlabs_voice_id"]
    for v in settings["voices"] or []:
        if v.get("id") == vid and v.get("name"):
            return str(v["name"]).strip().title()
    return DEFAULT_VOICE[1] if vid == DEFAULT_VOICE[0] else "an ElevenLabs voice you added"


def free_voice_name(settings: Settings) -> str:
    """The free Piper voice's name, from its file name (en_GB-alan-medium -> Alan)."""
    p = PiperTTS(settings)._find_voice()
    if p is None:
        return "none installed"
    parts = p.stem.split("-")
    return parts[1].title() if len(parts) > 1 else p.stem


def voice_facts(settings: Settings, router: "TTSRouter | None" = None) -> str:
    """Which voice Buddy is speaking in right now and why, for "what voice are you using?" (20 Dec 2026)."""
    eleven, free = eleven_voice_name(settings), free_voice_name(settings)
    st = credits.get(settings).status()
    lines = ["YOUR VOICE:",
             f"- Your ElevenLabs voice: {eleven} (model {settings['elevenlabs_model']}). It costs ElevenLabs credits.",
             f"- Your free backup voice: {free}, made by Piper. It runs on this Mac itself: no account, no internet, "
             "no credits, so it really is free and never runs out. It sounds more robotic than ElevenLabs."]
    month = (f" This month {st['month_left']:,} of {st['month_limit']:,} credits are left, {st['days_left']} days "
             "until the month resets." if "month_left" in st else "")
    blocked = router is not None and time.time() < router.eleven.blocked_until
    if settings["tts_engine"] == "piper":
        now = f"You're set to always use the free voice ({free})."
    elif not settings.secret("ELEVENLABS_API_KEY"):
        now = f"There's no ElevenLabs key, so everything is in the free voice ({free})."
    elif blocked:
        now = (f"ElevenLabs turned the last request down (out of credit, or a problem with the key), so you're on "
               f"the free voice ({free}) for now and try ElevenLabs again within the hour.")
    elif st["over"]:
        now = (f"Today's ElevenLabs share is used up ({st['today']:,} of {st['budget']:,} credits), so you're "
               f"speaking in the free voice ({free}) until midnight. {eleven} is back tomorrow.")
    elif st["saving"]:
        now = (f"You're speaking as {eleven} on ElevenLabs, but today's share is nearly used ({st['today']:,} of "
               f"{st['budget']:,} credits), so long things like stories go in the free voice ({free}).")
    else:
        today = f" Today: {st['today']:,} of {st['budget']:,} credits used." if st["budget"] else ""
        now = f"You're speaking as {eleven} on ElevenLabs.{today}"
    lines.append(f"- Right now: {now}{month}")
    last = getattr(router, "last_engine", "") if router is not None else ""
    if last:
        said = free if last.startswith("piper") else eleven
        how = " (a saved recording, no credits)" if "(" in last else ""
        lines.append(f"- The last thing you said was in {said}{how}.")
    lines.append("- Saved voices they can switch to: " + (", ".join(str(v.get("name")) for v in settings["voices"])
                 or "none") + ". The daily share is the month's leftover credits shared over the days left.")
    return "\n".join(lines)
