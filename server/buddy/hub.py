"""Connections and the voice loop.

Every WebSocket client is a Session. The ESP32 is a session with role "device"; each
open web page is a session with role "ui" and can act as a virtual device (streaming its
microphone), so the web page exercises exactly the same code path as the hardware.

How Buddy decides you're talking to it:
- "Hey buddy" after a moment of quiet always wakes it (chime, light, listening).
- "Buddy" in the middle of someone's sentence doesn't wake it straight away: the sentence is
  transcribed silently and the context check (listening.py) decides.
- While Buddy is on, the desk unit's audio is transcribed sentence by sentence on this
  computer and the context check decides whether each one is for Buddy ("let me ask you a
  question" works without the wake word). Saying "off" stops that until "hey buddy" again.

Wire protocol (both directions over one WebSocket):
  client -> server  binary: 16 kHz mono int16 PCM from the microphone
                    text:   JSON control messages ({"type": ...})
  server -> client  binary: [1 byte utterance seq] + 16 kHz mono int16 PCM to play
                    text:   JSON control/events
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import random
import re
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from fastapi import WebSocket

from . import board_limits, intents, timing
from .alarms import Alarm, AlarmStore, DAY_NAMES, spoken_time
from .audio import Leveller, peak_db, rms_dbfs
from .brain import CONVERSATION_IDLE_S, Brain, Conversation, Reply
from .claude import ClaudeLLM
from .config import MAX_REQUEST_SECONDS, Settings
from .contacts import ContactBook
from .listening import ContextJudge, finished, looks_like_answer, plainly_a_request
from .messaging import Messenger
from .calls import Calls
from .twilio_line import TwilioLine
from .memory import MemoryManager, MemoryStore
from .alarm_sounds import AlarmSounds
from .study import StudyStore, StudyWorker
from .loudness import Booster, clamp
from .music import MusicPlayer
from .speech import LiveVoice, SpeechStream
from .stt import LocalSTT, STTError
from .tts import ElevenLabsTTS, TTSRouter, TTSUnavailable
from .vad import CHUNK as VAD_CHUNK
from .vad import Endpointer, StreamingVad
from .voiceid import NAME_MATCH, VoiceID, VoiceIDError
from .wakeword import WakeDetector
from .weather import Weather

log = logging.getLogger("buddy.hub")
SR = 16000
BYTES_PER_S = SR * 2
SORRY = ["Sorry about that!", "Sorry, that was my alarm.", "Sorry about that."]
AS_I_WAS_SAYING = ["Sorry about that! As I was saying,", "Oh sorry, where was I? Right,",
                   "Sorry about that. Anyway, as I was saying,"]
YOU_WERE_SAYING = ["Oh sorry, you were saying?", "Sorry about that! What were you saying?", "Sorry! Go on, you were saying?"]
QUIET_INTENTS = ("off", "stop", "empty", "snooze", "error", "llm_error", "repeat", "carry_on", "more_memory")
# "One sec" is for real waits only. Dec 2026: at 1 s (then half a second) it came before almost every answer, and the
# answer then had to wait for it to finish: in 77 of 134 turns a finished answer sat waiting, 0.8 s in the middle case.
STILL_WORKING_AFTER_S = 3.0
FINISHED_AFTER_MS = 450  # a plainly finished question or command: answer after this much quiet, not the full pause
ASK_IF_FOR_ME_WITHIN_S = 90  # two "not for me" lines this close together: ask rather than ignore again
STILL_WORKING = ["One sec.", "Hmm, one sec.", "Just a sec."]
_ASKING = re.compile(r"\?\s*$|^\W*(who|what|when|where|which|why|how|is|are|was|were|does|do|did)\b", re.I)
_TELLING = re.compile(r"^\W*(can you|could you|will you|would you|please|set|play|turn|put|make|add|remind|tell|"
                      r"text|email|call|message|check|find|book|show|start|stop|change)\b", re.I)


def heard_you(text: str) -> str:
    """A little word so they know Buddy heard, when the answer's taking several seconds: "Hmm." to a question,
    "Okay." to something to do, "One sec." otherwise."""
    t = intents.strip_wake(text).strip()
    if _TELLING.search(t):
        return random.choice(["Okay.", "Okay, one sec.", "Sure."])
    if _ASKING.search(t):
        return random.choice(["Hmm.", "Hmm, one sec.", "Let me think."])
    return random.choice(STILL_WORKING)
# The day's warm-up (yellow fading light on the desk unit): at least this long so it's seen, at most this long.
WARM_UP_MIN_S = 3.0
WARM_UP_MAX_S = 45.0

# Played once when the desk unit is switched on: 16 kHz mono 16-bit.
# Sound effects, 16 kHz mono 16-bit (made from your mp3s: silence trimmed, peaks at -3 dB like the voice).
_SOUNDS = Path(__file__).resolve().parent.parent / "sounds"


def _sound(name: str) -> bytes:
    f = _SOUNDS / f"{name}.pcm"
    return f.read_bytes() if f.exists() else b""


def user_sound(data_dir, name: str) -> bytes:
    """A sound the user chose (data/sounds/<name>.pcm: 16 kHz mono). Kept under 1.5 s: that's all the desk unit's
    speaker buffer holds at once (firmware/LIMITS.md), and these are sent in one go like the wake noise."""
    from pathlib import Path
    f = Path(data_dir) / "sounds" / f"{name}.pcm"
    try:
        raw = f.read_bytes()[: int(1.5 * BYTES_PER_S)] if f.exists() else _sound(name)
    except OSError:
        return b""
    # Played at half loudness (Dec 2026: the calling, sent and received sounds were too loud next to Buddy's voice).
    pcm = np.frombuffer(raw[: len(raw) - len(raw) % 2], dtype=np.int16)
    return (pcm * USER_SOUND_GAIN).astype(np.int16).tobytes()


USER_SOUND_GAIN = 0.5


STARTUP_SOUND = _sound("startup")  # the desk unit has just been switched on
WAKE_SOUND = _sound("wake")  # it's sure it heard "hey buddy" (not when it listens again for an answer)
NOTHING_SOUND = _sound("nothing_heard")  # it was listening, but you didn't say anything
# Once a term (on the first school day back) Buddy checks on Bromcom whether THIS week is week A or week B,
# in case a holiday changed the pattern. Buddy works out the Monday itself: it's the week the check ran in.
WEEK_TASK = (
    "On the user's Bromcom student portal (https://www.bromcomvle.com/, sign in with the school account using "
    "'Sign in with Google' if asked), open My Timetable and find whether THIS school week (today's) is "
    "Week A or Week B (look for a 'Week A' / 'Week B' label, or the week name shown above the timetable). Then "
    "call finish with summary set to ONLY this JSON: {\"week\": \"A\"} (or \"B\"). If you can't tell for sure, "
    "finish with {\"week\": \"\"}.")
# Once a term Buddy reads the school's own term dates, so it knows half terms, INSET days and the end of term,
# and the school's list of Week A weeks if it publishes one.
CALENDAR_TASK = (
    "Find Christ's School Richmond's term dates for this school year and next (the school's website, "
    "christs.richmond.sch.uk: its calendar or term dates page, or a term dates PDF there). Then call finish with "
    "summary set to ONLY this JSON, nothing else: {\"off\": [{\"from\": \"YYYY-MM-DD\", \"to\": \"YYYY-MM-DD\", "
    "\"what\": \"October half term\"}, ...]} listing every weekday students are NOT in school: half terms, "
    "Christmas, Easter and summer holidays, bank holidays and INSET / training days (from-to inclusive). If the "
    "school also publishes which weeks are Week A, add \"week_a_mondays\": [\"YYYY-MM-DD\", ...] (the Monday of "
    "each Week A); leave it out if not.")

VOICE_LEARN_PER_DAY = 30  # voiceprints added per person per day while talking
YES_NAME = re.compile(r"\b(yes|yeah|yep|yup|right|correct|that's (me|right|it)|spot on)\b", re.I)
NO_NAME = re.compile(r"\b(no|nope|nah|wrong|not quite)\b", re.I)
HOMEWORK_URL = "https://www.bromcomvle.com/Homework"
# One Claude call turns the homework page's text into a short spoken list (much cheaper than clicking through it).
HOMEWORK_READ = (
    "Below is all the text on a student's Bromcom homework page, read at 5am on {today}. List the homework still to "
    "do that is due {tomorrow} or later, soonest first: for each piece one short spoken sentence with the subject, "
    "the due day, and what to do in a few words. Leave out anything due today or earlier, and anything marked as "
    "handed in or completed. If there's none, say \"No homework due.\" Reply with only those sentences. If the text "
    "isn't a homework list at all (a sign-in page, an error, an empty page), reply with exactly: NOT_HOMEWORK_PAGE")


def homework_day_skip(day, calendar) -> str:
    """Why the 5am homework check doesn't run today, or "" if it does. Saturdays and school holidays are skipped;
    Sunday still runs (homework for Monday), unless Monday is a holiday too."""
    from datetime import timedelta
    if day.weekday() == 5:
        return "Saturday"
    if day.weekday() == 6:
        return calendar.why_off(day + timedelta(days=1))
    return calendar.why_off(day)


class Session:
    def __init__(self, hub: "Hub", ws: WebSocket, role: str, name: str):
        self.hub = hub
        self.ws = ws
        self.role = role
        self.name = name
        self.id = f"{role}-{name}-{id(self) % 10000}"
        self.connected_at = time.time()
        self.send_lock = asyncio.Lock()
        self.state = "idle"
        self.hands_free = role == "device"
        self.detector: WakeDetector | None = None
        self.vad: StreamingVad | None = None
        self.preroll: collections.deque = collections.deque()
        self.preroll_samples = 0
        self.vad_history: collections.deque = collections.deque(maxlen=int(3.0 * SR / VAD_CHUNK))
        self.capture: list[np.ndarray] = []
        self.endpointer: Endpointer | None = None
        self.silent: str | None = None  # listening without telling anyone: "wake" | "context" | "room"
        self.mentioned = False  # the wake word fired somewhere inside the sentence being captured
        self.captured = 0  # samples heard since this capture started (not counting the pre-roll)
        self.quiet_until = 0.0  # don't take Buddy's own voice for someone talking
        self.ptt = False
        self.follow = False
        self.inbox: asyncio.Queue = asyncio.Queue(maxsize=400)
        self.worker: asyncio.Task | None = None
        self.speak_task: asyncio.Task | None = None
        self.mic_test = False  # being tested: transcribe everything live for the Mic test page
        self.mic_test_viewer: "Session | None" = None
        self.mic_test_until = 0.0
        self.enroll_name = ""  # Your voice tab: add what's said in the mic test to this person's voice
        self.enroll_mode = ""  # "name": they're saying their own name over and over (name prints)
        self.speaker: dict = {}  # who said the sentence being answered
        self.early: dict | None = None  # words being written down at the first pause (before the end)
        self.reply_task: asyncio.Task | None = None  # the answer being worked out (cancelled if cut off)
        self.sound_until = 0.0  # a sound effect is playing until then
        self.woken = False  # this listen started with "hey buddy" (not a follow-up)
        self.cut_in = False  # this listen started by cutting in while Buddy talked
        self.barge_buf: list[np.ndarray] = []  # the last 2 s heard while Buddy talks
        self.barge_voiced = 0.0
        self.barge_checking = False
        self.live_task: asyncio.Task | None = None  # an ElevenLabs connection opened early (warm)
        self.turn_audio: np.ndarray | None = None  # what they said, to learn their voice from
        self.mt_buf: list[np.ndarray] = []
        self.mt_silence = 0
        self.mt_busy = False
        self.mt_last_partial = 0.0
        self.mt_peak = 0.0
        self.mt_clipped = 0
        self.speaking_text = ""  # the answer being spoken now
        self.speak_started: float | None = None
        self.speak_total_s = 0.0
        self.interrupted_text = ""  # the answer they cut into (its echo may open their next words)
        self.interrupted_at = 0.0
        self.relistened = False  # already gave them a second go after not making out their words
        self.interim_task: asyncio.Task | None = None  # a "one sec, I'll check" line still playing
        self.seq = 0
        self.playback_done = asyncio.Event()
        self.ringing: str | None = None
        # An alarm that breaks into a conversation pauses it, and Buddy picks it up afterwards.
        self.paused: dict | None = None
        self.turns = 0  # answers given, to tell whether they moved on while the alarm rang
        self.last_intent = ""
        self.turn_running = 0
        # While an alarm rings, listen for "stop" or "snooze" without "hey buddy".
        self.ring_buf: list[np.ndarray] = []
        self.ring_speech = 0.0
        self.ring_quiet = 0.0
        self.call = None  # the phone call this unit is on (calls.py), or None
        self.call_seq, self.call_sent = -1, 0
        self.ring_busy = False
        self.level_db = -120.0
        self.last_level_push = 0.0
        self.info: dict = {}
        self.verify_times: collections.deque = collections.deque(maxlen=200)
        self.booster = Booster()

    # ---------- sending ----------
    async def send_json(self, msg: dict) -> None:
        try:
            async with self.send_lock:
                await self.ws.send_text(json.dumps(msg))
        except Exception:  # noqa: BLE001 - a dead socket is handled by the receive loop
            pass

    async def send_audio(self, seq: int, pcm: bytes) -> None:
        if self.role == "device":  # volume 11-30: louder than the board can go by itself
            pcm = self.booster.process(pcm, self.hub.brain.volume)
        async with self.send_lock:
            await self.ws.send_bytes(bytes([seq]) + pcm)

    async def set_state(self, state: str, force: bool = False) -> None:
        if state == self.state and not force:
            return
        self.state = state
        await self.send_json({"type": "state", "state": state})
        await self.hub.broadcast_ui({"type": "event", "kind": "state", "session": self.id,
                                     "role": self.role, "state": state}, exclude=self)

    def evening_quiet(self) -> bool:
        """After 6pm (until 6am): no "hey buddy" noise and no "didn't hear anything" noise (Dec 2026)."""
        start, end = int(self.hub.settings["evening_quiet_from"]), int(self.hub.settings["evening_quiet_until"])
        hour = self.hub.brain.now().hour
        return start != end and (start <= hour or hour < end if start > end else start <= hour < end)

    async def earcon(self, name: str) -> None:
        if name == "nospeech":
            if not self.evening_quiet():
                await self.play_sound(NOTHING_SOUND)  # listened, but you said nothing
            return
        # No beeps when Buddy listens, finishes hearing you or can't hear you: the light shows it.
        # Only alarm and reminder chimes still sound.
        if name in ("chime",):
            await self.send_json({"type": "earcon", "name": name})

    async def play_startup_sound(self) -> None:
        """The "I'm on" sound, streamed like speech so it follows Buddy's volume."""
        await self.play_sound(STARTUP_SOUND)

    async def wake_sound(self) -> None:
        """Buddy is sure it heard "hey buddy". Not in the evening: the light is enough then."""
        if not self.evening_quiet():
            await self.play_sound(WAKE_SOUND)

    async def wake_sound_once(self) -> None:
        """The wake noise, unless it was just made for this same "hey buddy"."""
        if time.time() - getattr(self, "wake_sounded_at", 0.0) > 20:
            self.wake_sounded_at = time.time()
            await self.wake_sound()

    # ---------- a phone call's sound (calls.py) ----------
    async def call_audio_start(self) -> None:
        """The other phone answered: the speaker now plays the call (one long stream of sound)."""
        if self.state == "speaking":
            await self.stop_speaking()
        await self._call_stream()

    async def _call_stream(self) -> None:
        self.seq = (self.seq + 1) % 256
        self.call_seq, self.call_sent = self.seq, 0
        await self.set_state("speaking", force=True)
        await self.send_json({"type": "audio_start", "seq": self.seq, "rate": SR, "text": ""})

    async def call_audio(self, pcm: bytes) -> None:
        """A piece of the other person's voice. It arrives at talking speed, so it's passed straight on: the
        desk unit's 1.5 s of speaker room smooths out Wi-Fi hiccups."""
        if self.seq != self.call_seq:  # something else used the speaker (an alarm): take it back
            await self._call_stream()
        await self.send_audio(self.call_seq, pcm)
        self.call_sent += len(pcm)

    async def call_audio_end(self) -> None:
        await self.send_json({"type": "stop_audio", "seq": self.call_seq})
        self.seq = (self.seq + 1) % 256
        self.call_seq = -1
        self.quiet_until = time.time() + 1.0
        await self.set_state("idle")

    async def play_sound(self, pcm: bytes) -> None:
        """A short sound effect through Buddy's speaker (follows the volume, doesn't change the light)."""
        if not pcm or not self.hub.settings["sound_effects"]:
            return
        # Don't take the sound effect for someone talking: while it plays (plus its echo in the room),
        # listening ignores it and "hey buddy" / room listening waits.
        dur = len(pcm) / 2 / SR + 0.25
        self.quiet_until = max(self.quiet_until, time.time() + dur)
        self.sound_until = time.time() + dur
        ep = self.endpointer
        if ep is not None:
            ep.ignore_chunks = max(ep.ignore_chunks, ep.chunks + int(dur / ep.chunk_s))
        self.seq = (self.seq + 1) % 256
        seq = self.seq
        await self.send_json({"type": "audio_start", "seq": seq, "rate": SR, "text": ""})
        for i in range(0, len(pcm), 3200):
            await self.send_audio(seq, pcm[i:i + 3200])
        await self.send_json({"type": "audio_end", "seq": seq, "bytes": len(pcm)})
        self.sound_until = time.monotonic() + len(pcm) / BYTES_PER_S

    # ---------- mic test ----------
    async def _mic_test_audio(self, pcm: np.ndarray, probs: list[float]) -> None:
        """Live transcription for the Mic test page: partial text while you talk, final text after."""
        if time.time() > self.mic_test_until or not self.mic_test_viewer:
            self.mic_test = False
            return
        peak = float(np.abs(pcm.astype(np.int32)).max()) if len(pcm) else 0.0
        self.mt_peak = max(self.mt_peak * 0.9, peak)
        self.mt_clipped += int(np.sum(np.abs(pcm.astype(np.int32)) >= 32000))
        voiced = any(p >= 0.5 for p in probs)
        if voiced or self.mt_buf:
            self.mt_buf.append(pcm)
        self.mt_silence = 0 if voiced else self.mt_silence + len(pcm)
        stats = {"db": round(self.level_db, 1),
                 "peak_db": round(20 * np.log10(max(self.mt_peak, 1.0) / 32768), 1), "clipped": self.mt_clipped}
        audio_s = sum(len(b) for b in self.mt_buf) / SR
        if self.mt_buf and (self.mt_silence > SR * 0.7 or audio_s > 12):
            audio = np.concatenate(self.mt_buf)
            self.mt_buf, self.mt_silence = [], 0
            asyncio.create_task(self._mic_test_send(audio, final=True, stats=stats))
        elif self.mt_buf and not self.mt_busy and time.time() - self.mt_last_partial > 0.8 and audio_s > 0.5:
            self.mt_last_partial = time.time()
            asyncio.create_task(self._mic_test_send(np.concatenate(self.mt_buf), final=False, stats=stats))
        elif time.time() - self.mt_last_partial > 0.5 and not self.mt_buf:
            self.mt_last_partial = time.time()
            await self.mic_test_viewer.send_json({"type": "event", "kind": "mic_test", **stats})

    async def _mic_test_send(self, audio: np.ndarray, final: bool, stats: dict) -> None:
        if not final:
            self.mt_busy = True
        t0 = time.monotonic()
        try:
            text = await self.hub.stt.transcribe(audio, "", max(0.5, len(audio) / SR))
        except STTError as e:
            text = f"[ears error: {e}]"
        finally:
            if not final:
                self.mt_busy = False
        ms = int((time.monotonic() - t0) * 1000)
        who: dict = {}
        if final and self.enroll_name and self.mic_test_viewer and self.enroll_mode == "name":
            try:
                res = await asyncio.to_thread(self.hub.voiceid.add_name_audio, self.enroll_name, audio)
                await self.mic_test_viewer.send_json({"type": "event", "kind": "voice_name", **res})
            except VoiceIDError as e:
                await self.mic_test_viewer.send_json({"type": "event", "kind": "voice_name", "error": str(e)})
        elif final and self.enroll_name and self.mic_test_viewer:
            source = "desk unit mic" if self.role == "device" else "browser mic"
            try:
                res = await asyncio.to_thread(self.hub.voiceid.add_audio, self.enroll_name, audio, source)
                await self.mic_test_viewer.send_json({"type": "event", "kind": "voice_enroll", **res})
            except VoiceIDError as e:
                await self.mic_test_viewer.send_json({"type": "event", "kind": "voice_enroll", "error": str(e)})
        elif final:
            who = await self.hub.who_spoke(audio)
        if self.mic_test_viewer:
            await self.mic_test_viewer.send_json({
                "type": "event", "kind": "mic_test", "text": text, "final": final, "ms": ms,
                "engine": self.hub.stt.status().get("engine", ""), "seconds": round(len(audio) / SR, 1),
                **({"speaker": who.get("name", ""), "learning": who.get("learning", ""),
                    "voice_score": who.get("score", 0.0)} if who else {}), **stats})

    # ---------- audio in ----------
    def feed(self, pcm_bytes: bytes) -> None:
        if self.call is not None:  # on a phone call: the mic goes to the other phone
            self.call.mic(np.frombuffer(pcm_bytes[: len(pcm_bytes) - len(pcm_bytes) % 2], dtype=np.int16))
        if not self.hands_free and not self.ptt and self.state != "listening" and not self.mic_test:
            return
        pcm = np.frombuffer(pcm_bytes[: len(pcm_bytes) - len(pcm_bytes) % 2], dtype=np.int16)
        try:
            self.inbox.put_nowait(pcm)
        except asyncio.QueueFull:
            pass  # we're behind; dropping audio beats growing latency forever
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._audio_worker())

    async def _audio_worker(self) -> None:
        if self.detector is None:
            self.detector = WakeDetector()
            self.vad = StreamingVad()
        while True:
            pcm = await self.inbox.get()
            parts = [pcm]
            while not self.inbox.empty():
                parts.append(self.inbox.get_nowait())
            pcm = np.concatenate(parts)
            s = self.hub.settings
            try:
                # Work in 120 ms slices so that, even when we fall behind and a big batch
                # arrives at once, the pre-roll is cut relative to the moment of the wake word.
                for start in range(0, len(pcm), 1920):
                    piece = pcm[start:start + 1920]
                    run_wake = self.hands_free and not self.mic_test and (self.state != "listening" or bool(self.silent))
                    wake, probs = await asyncio.to_thread(
                        self._analyze, piece, run_wake, float(s["wake_threshold"]), float(s["wake_verify_threshold"]))
                    await self._on_audio(piece, wake, probs)
            except Exception:  # noqa: BLE001
                log.exception("audio processing failed")

    def _analyze(self, pcm, run_wake: bool, thr: float, verify_thr: float):
        wake = self.detector.feed(pcm, thr, verify_thr) if run_wake else None
        probs = self.vad.feed(pcm)
        return wake, probs

    def _push_preroll(self, pcm: np.ndarray) -> None:
        self.preroll.append(pcm)
        self.preroll_samples += len(pcm)
        while self.preroll_samples - len(self.preroll[0]) > 3 * SR:
            self.preroll_samples -= len(self.preroll.popleft())

    def _take_preroll(self, seconds: float) -> np.ndarray:
        if not self.preroll:
            return np.zeros(0, dtype=np.int16)
        audio = np.concatenate(list(self.preroll))
        return audio[-int(seconds * SR):]

    async def _on_audio(self, pcm: np.ndarray, wake, probs: list[float]) -> None:
        self._push_preroll(pcm)
        self.vad_history.extend(probs)
        now = time.time()
        self.level_db = max(self.level_db - 3, rms_dbfs(pcm))
        if now - self.last_level_push > 0.25:
            self.last_level_push = now
            score = self.detector.take_peak() if self.detector else 0.0
            await self.hub.broadcast_ui({"type": "event", "kind": "level", "session": self.id,
                                         "db": round(self.level_db, 1), "wake": round(score, 3)})

        if self.call is not None:
            # On a phone call Buddy doesn't listen in. A clear "hey buddy" hangs up.
            if wake is not None and wake.confident and wake.score >= float(
                    self.hub.settings.get("wake_sure_threshold", 0.8)):
                await self.hub.calls.hang_up()
            return
        if self.mic_test:
            await self._mic_test_audio(pcm, probs)
            return  # Buddy doesn't react while its mic is being tested

        if self.state == "listening":
            self.capture.append(pcm)
            self.captured += len(pcm)
            if self.silent and wake and wake.confident and wake.score >= float(
                    self.hub.settings.get("wake_sure_threshold", 0.8)):
                # Measured in audio, not clock time: audio can arrive in bursts over Wi-Fi.
                if self.silent == "room" and self.captured / SR > 1.8:
                    self.mentioned = True  # "buddy" mid-sentence: let the context check decide
                else:
                    await self._promote(wake)  # "hey buddy" started the sentence: wake for real
            if self.ptt:
                return
            result = self.endpointer.update(probs)
            if result:
                await self._finish_capture(result)
            else:
                self._maybe_transcribe_early()
                if self._said_it_all():
                    await self._finish_capture("end")
            return

        if not self.hands_free:
            return
        if self.ringing and self.role == "device":
            self._ring_listen(pcm, probs)
        if self.state == "speaking":
            self._barge_listen(pcm, probs)
        if wake is not None and self.state == "speaking" and self._saying_own_name():
            wake = None  # it heard itself say "buddy"
        if wake is not None:
            quiet = self._quiet_before()
            # While Buddy talks its own voice fills the room, so a clear "hey buddy" interrupts anyway.
            sure = wake.score >= float(self.hub.settings.get("wake_sure_threshold", 0.8))
            log.info("hey buddy heard: score %.2f, %s, room %s", wake.score, "sure" if sure else "not sure",
                     "quiet" if quiet else "not quiet")
            if (wake.confident and not sure and self.state == "idle" and not self.ringing
                    and self._verify_allowed(now)):
                # Probably "hey buddy", but not sure: no noise, no light. Listen quietly; the words decide.
                self.verify_times.append(now)
                await self.start_listening(preroll_s=2.2 if quiet else 3.0, silent="wake" if quiet else "context",
                                           earcon=False)
                self.mentioned = not quiet
                return
            if wake.confident and (quiet or self.state == "speaking") and (
                    self.state in ("idle", "speaking") or self.ringing):
                was_off = self.state == "idle" and not self.ringing
                await self.hub.broadcast_ui({"type": "event", "kind": "wake", "session": self.id,
                                             "score": round(wake.score, 3), "confident": True})
                if self.state == "speaking":
                    await self.stop_speaking()
                if self.ringing:
                    await self.send_json({"type": "alarm_stop"})
                self.hub.set_awake(True)
                if was_off:
                    self.hub._soon(self.wake_sound())  # only when Buddy was off (not when cutting in)
                await self.start_listening(preroll_s=0.8, earcon=True)
                self.woken = was_off  # cutting in isn't waking it: no "didn't hear you" sound
                self.cut_in = not was_off and not self.ringing
                return
            if self.state == "idle" and self._verify_allowed(now):
                self.verify_times.append(now)
                if quiet:  # a soft or unclear "hey buddy" out of nowhere: check what was said
                    await self.start_listening(preroll_s=2.2, silent="wake", earcon=False)
                else:  # said mid-sentence: hear the whole sentence, then judge it in context
                    if wake.confident and sure:
                        # A clear "hey buddy" in a room that isn't quiet (the TV, people talking: most evenings).
                        # Dec 2026: it answered but never made its noise then, so it seemed to be in a quiet mood.
                        self.hub._soon(self.wake_sound_once())
                    await self.start_listening(preroll_s=3.0, silent="context", earcon=False)
                    self.mentioned = True
                return
        if (self.role == "device" and self.state == "idle" and not self.ringing and now >= self.quiet_until
                and self.hub.room_listening_active() and probs and max(probs) > 0.6):
            await self.start_listening(preroll_s=0.6, silent="room", earcon=False, no_speech_s=3.0)

    def _maybe_transcribe_early(self) -> None:
        """At the first short pause, start writing down what's been said so far. If they don't carry on,
        the words are ready the moment the end-of-speech wait is over; if they do, it's thrown away."""
        ep, s = self.endpointer, self.hub.settings
        if not (ep and ep.started and s["early_transcribe"]) or not self.capture:
            return
        if ep.silent_run * ep.chunk_s * 1000 < 250:
            return
        if self.early and self.early["speech_chunks"] == ep.speech_chunks:
            return  # already started on exactly this
        if self.early:
            self.early["task"].cancel()  # an earlier pause: they carried on talking after it
        audio = np.concatenate(self.capture)
        self.early = {"speech_chunks": ep.speech_chunks, "samples": len(audio),
                      "task": asyncio.create_task(self.hub.stt.transcribe(audio, "", ep.speech_seconds))}

    def _said_it_all(self) -> bool:
        """The words so far are a whole question or command and they've gone quiet: no need to wait any longer."""
        ep, early = self.endpointer, self.early
        if (self.silent or self.hub.conv.pending or not early or not early["task"].done()
                or early["task"].cancelled() or early["task"].exception()
                or early["speech_chunks"] != ep.speech_chunks
                or ep.silent_run * ep.chunk_s * 1000 < FINISHED_AFTER_MS):
            return False
        return finished(early["task"].result(), asked=self.follow_up == "question")

    def _take_early(self) -> "asyncio.Task | None":
        """The early transcription, if nothing new was said after it started."""
        early, self.early = self.early, None
        if not early:
            return None
        if self.endpointer and early["speech_chunks"] == self.endpointer.speech_chunks:
            return early["task"]
        early["task"].cancel()  # they carried on talking: it's missing words
        return None

    def _ring_listen(self, pcm: np.ndarray, probs: list[float]) -> None:
        """While an alarm rings: when someone says something short, check whether it was "stop" or
        "snooze". Only those words count, so the alarm's own sound can't set anything off."""
        self.ring_buf.append(pcm)
        while sum(len(x) for x in self.ring_buf) > 3 * SR:
            self.ring_buf.pop(0)
        if probs and max(probs) > 0.5:
            self.ring_speech += len(pcm) / SR
            self.ring_quiet = 0.0
        else:
            self.ring_quiet += len(pcm) / SR
        # A short burst of speech that has just ended, or 2 s of sound (talking over the alarm).
        if (self.ring_speech >= 0.25 and self.ring_quiet >= 0.35) or self.ring_speech >= 2.0:
            audio = np.concatenate(self.ring_buf)
            self.reset_ring_ears()
            if not self.ring_busy:
                self.ring_busy = True
                asyncio.create_task(self.hub.ring_heard(self, audio))
        elif self.ring_quiet > 1.5:
            self.ring_speech = 0.0

    def _barge_listen(self, pcm: np.ndarray, probs: list[float]) -> None:
        """While Buddy talks: someone talking over it for over half a second, whose voice Buddy knows,
        cuts it off (no "hey buddy" needed). Its own voice comes back through the mic too, which is why
        the voice has to be recognised: only people saved on the Your voice tab can do this."""
        s = self.hub.settings
        if not s["barge_in"] or not self.hub.voiceid.people:
            return
        self.barge_buf.append(pcm)
        while sum(len(x) for x in self.barge_buf) > 2 * SR:
            self.barge_buf.pop(0)
        talking = bool(probs) and max(probs) > 0.6
        step = len(pcm) / SR
        self.barge_voiced = self.barge_voiced + step if talking else max(0.0, self.barge_voiced - step / 2)
        if self.barge_voiced >= 0.8 and not self.barge_checking:
            self.barge_checking = True
            asyncio.create_task(self._barge_check(np.concatenate(self.barge_buf)))

    async def _barge_check(self, audio: np.ndarray) -> None:
        try:
            who = await self.hub.who_spoke(audio)
        finally:
            self.barge_checking = False
        sure = float(who.get("score", 0)) >= float(self.hub.settings["voice_id_threshold"]) + 0.05
        if who.get("name") and sure and self.state == "speaking":
            self.hub.record("interrupted", session=self.id, by=who["name"], score=who.get("score"))
            await self.stop_speaking()
            # Listen from a moment ago, so the words they said over Buddy are kept.
            await self.start_listening(preroll_s=1.6, earcon=False)
            self.cut_in = True
        else:
            self.barge_voiced = 0.0  # Buddy's own voice, or someone it doesn't know: carry on

    def reset_ring_ears(self) -> None:
        self.ring_buf, self.ring_speech, self.ring_quiet = [], 0.0, 0.0

    async def _promote(self, wake) -> None:
        """A silent capture turned out to start with "hey buddy": chime and light up as usual."""
        self.silent = None
        self.woken = True
        self.hub.set_awake(True)
        self.warm_up()
        self.hub._soon(self.wake_sound())
        await self.earcon("wake")
        await self.set_state("listening", force=True)
        await self.hub.broadcast_ui({"type": "event", "kind": "wake", "session": self.id,
                                     "score": round(wake.score, 3), "confident": True})

    def _quiet_before(self) -> bool:
        """Was it quiet just before the wake word? It fires ~0.9 s into "hey buddy", so look at the
        1.3 s before that. Mostly silence there means "hey buddy" came out of nowhere."""
        probs = list(self.vad_history)
        phrase, before = int(0.9 * SR / VAD_CHUNK), int(1.3 * SR / VAD_CHUNK)
        window = probs[-(phrase + before):-phrase] if len(probs) > phrase else []
        if not window:
            return True
        return sum(p > 0.5 for p in window) / len(window) < 0.3

    def _verify_allowed(self, now: float) -> bool:
        recent = [t for t in self.verify_times if now - t < 3600]
        if recent and now - recent[-1] < 4:
            return False
        return len(recent) < 300

    # ---------- listening ----------
    async def start_listening(self, preroll_s: float = 0.0, silent: str | None = None, earcon: bool = True,
                              ptt: bool = False, no_speech_s: float = 6.0, ignore_s: float = 0.0) -> None:
        s = self.hub.settings
        self.silent = silent
        self.mentioned = False
        self.captured = 0
        self.woken = False  # set right after, if "hey buddy" started this listen
        self.cut_in = False
        self.follow_up = ""  # this listen is Buddy waiting for a reply ("question" or just "after" it spoke)
        if self.early:
            self.early["task"].cancel()
        self.early = None
        self.ptt = ptt
        pre = self._take_preroll(preroll_s) if preroll_s else np.zeros(0, dtype=np.int16)
        self.capture = [pre] if len(pre) else []
        # Listening for real (the light is on): a quieter voice still counts. Silent captures (checking
        # room talk) keep the stricter default so the TV or the radio doesn't keep them going.
        on = 0.5 if silent else min(0.5, max(0.1, float(s["listen_sensitivity"])))
        self.endpointer = Endpointer(silence_ms=int(s["end_of_speech_ms"]), no_speech_s=no_speech_s,
                                     max_s=float(s["max_listen_s"]) + preroll_s, on=on, off=0.35, keep=0.5,
                                     ignore_s=max(ignore_s, getattr(self, "sound_until", 0) - time.time()))
        if preroll_s:
            n = int(preroll_s * SR / VAD_CHUNK)
            self.endpointer.update(list(self.vad_history)[-n:])
        if self.detector and not silent:
            self.detector.reset()
        if earcon:
            await self.earcon("wake")
        if not silent:
            self.warm_up()
            await self.set_state("listening")
        else:
            self.state = "listening"  # silent: no LED, no chime unless it turns out to be for Buddy

    async def end_ptt(self) -> None:
        if self.state == "listening" and self.ptt:
            await self._finish_capture("end")

    async def _finish_capture(self, reason: str) -> None:
        audio = np.concatenate(self.capture) if self.capture else np.zeros(0, dtype=np.int16)
        silent, self.silent, self.ptt = self.silent, None, False
        mentioned, self.mentioned = self.mentioned, False
        follow_up, self.follow_up = self.follow_up, ""
        speech_s = self.endpointer.speech_seconds if self.endpointer else 0.0
        # When you actually stopped talking: the end-of-speech wait is the trailing quiet it just waited for.
        now = time.monotonic()
        quiet_s = self.endpointer.silent_run * self.endpointer.chunk_s if (self.endpointer and reason == "end") else 0.0
        timer = timing.TurnTimer(speech_end=now - quiet_s, endpoint=now) if self.hub.settings["timing_log"] else None
        early = self._take_early()
        self.capture = []
        if reason == "timeout" or len(audio) < SR * 0.3:
            if self.early:
                self.early["task"].cancel()
                self.early = None
            if not silent and self.endpointer:
                self.hub.record("no_speech", session=self.id, waited_s=round(len(audio) / SR, 1),
                                loudest_speech=round(self.endpointer.peak, 2),
                                needed=self.endpointer.on)
                self.hub.trouble.append((time.time(), "not_heard"))
            self.state = "idle"
            await self.send_json({"type": "state", "state": "idle"})
            rest = self.hub.conv.interrupted if self.cut_in else ""
            self.cut_in = False
            if rest and not silent:
                # It stopped for nothing (most likely its own voice): carry on where it was.
                self.hub.record("false_cut_in", session=self.id)
                self.hub.conv.interrupted = ""
                await self.speak(rest)
                return
            if not silent and self.woken:  # only after "hey buddy", not a follow-up listen
                await self.earcon("nospeech")
            return
        if silent:
            self.state = "thinking"  # still silent until the transcript shows it's for Buddy
        else:
            await self.set_state("thinking")
            if self.woken:  # the "got it" noise only after a clear "hey buddy", not every follow-up
                await self.earcon("end")
        asyncio.create_task(self.hub.process_audio(self, audio, speech_s, silent, mentioned, timer=timer, early=early,
                                                   follow_up=follow_up))

    # ---------- warm connections ----------
    def warm_up(self) -> None:
        """Someone's about to ask something: connect to Claude and the voice now, while they talk,
        so neither connection has to be made after the question is ready."""
        s = self.hub.settings
        if not s["warm_connections"]:
            return
        self.hub._soon(self.hub.llm.warm())
        eleven = getattr(self.hub.tts, "eleven", None)
        if not (s["stream_replies"] and s["tts_engine"] in ("auto", "elevenlabs") and eleven is not None
                and eleven.available):
            return
        if self.live_task is not None and not self.live_task.done():
            return  # already connecting
        if self.live_task is not None and self.live_task.done() and not self.live_task.cancelled() \
                and self.live_task.exception() is None and self.live_task.result().fresh():
            return  # still open from a moment ago
        self._drop_live()

        async def connect() -> LiveVoice:
            live = LiveVoice(s)
            await live.open()
            return live
        self.live_task = asyncio.create_task(connect())

    async def take_live(self) -> LiveVoice | None:
        """The warm voice connection, if there is a good one (waiting a moment if it's still opening)."""
        task, self.live_task = self.live_task, None
        if task is None:
            return None
        try:
            live = await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
        except Exception:  # noqa: BLE001 - not ready or failed: the stream opens its own
            task.add_done_callback(lambda t: t.cancelled() or t.exception() or self.hub._soon(t.result().close()))
            return None
        return live if live.fresh() else None

    def stop_stream(self, speech) -> None:
        """An answer that was being got ready isn't wanted: stop writing it out as sound."""
        speech.end()
        if self.speak_task and not self.speak_task.done():
            self.speak_task.cancel()

    def _drop_live(self) -> None:
        task, self.live_task = self.live_task, None
        if task is None:
            return
        if task.done():
            if not task.cancelled() and task.exception() is None:
                self.hub._soon(task.result().close())
        else:
            task.cancel()

    # ---------- speaking ----------
    async def interim(self, text: str) -> None:
        """Say a short "one sec" line while the real answer is still being worked on. Doesn't wait."""
        if self.interim_task and not self.interim_task.done():
            return
        await self.hub.broadcast_ui({"type": "event", "kind": "transcript", "session": self.id,
                                     "role": "assistant", "text": text, "intent": "one_sec"})
        stream = getattr(self, "live_stream", None)
        if stream is not None and not stream.ended:
            # An answer is being spoken as it's written: the line joins that same run of speech, in order.
            # Dec 2026: played on its own it overlapped the answer, so Buddy cut itself off and jumped about.
            stream.add_text(text)
            return
        self.interim_heard = False
        self.interim_task = asyncio.create_task(self._speak(text, False, after="thinking"))

    async def _after_interim(self) -> None:
        """The answer's ready. A "one sec" that's being said gets finished; one that hasn't made a sound yet is
        dropped, so it never holds the answer up."""
        task = self.interim_task
        if not task or task.done():
            return
        if not self.interim_heard:
            task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=8.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass

    async def speak(self, text: str, then_listen: bool = False) -> None:
        await self._after_interim()
        if self.speak_task and not self.speak_task.done():
            self.speak_task.cancel()
        self.speak_task = asyncio.create_task(self._speak(text, then_listen))
        try:
            await self.speak_task
        except asyncio.CancelledError:
            pass

    async def _speak(self, text: str, then_listen: bool, after: str = "idle") -> None:
        if not text:
            await self.set_state("idle")
            return
        await self._play(self.hub.tts.stream(text), lambda: text, lambda: then_listen, after, hold_s=0.5,
                         engine=lambda: self.hub.tts.last_engine)

    async def speak_stream(self, speech) -> None:
        """Speak an answer while it's still being written (speech.SpeechStream)."""
        await self._after_interim()
        if self.speak_task and not self.speak_task.done():
            self.speak_task.cancel()
        hold = max(0.05, int(self.hub.settings["play_hold_ms"]) / 1000)
        self.live_stream = speech  # "one sec" lines join this from here on (see interim)
        self.speak_task = asyncio.create_task(self._play(
            speech.pcm(), lambda: speech.text, lambda: speech.then_listen, "idle", hold_s=hold,
            engine=lambda: speech.engine, gaps=speech))
        try:
            await self.speak_task
        except asyncio.CancelledError:
            pass
        finally:
            if getattr(self, "live_stream", None) is speech:
                self.live_stream = None

    async def _play(self, pcm_iter, text_of, then_listen_of, after: str, hold_s: float, engine, gaps=None) -> None:
        """Send sound to the speaker as it arrives. Nothing happens (no light, no "speaking") until the
        first sound is ready. text_of / then_listen_of are read as they change (streamed answers grow)."""
        seq = None
        answer = after == "idle"  # a real answer (not a "one sec"): remember it, in case they cut in
        sent = 0
        t0 = time.monotonic()
        # The board holds 1.5 s of sound. Keep it about 0.8 s ahead: enough to ride out Wi-Fi
        # hiccups, never so much that it overflows and drops pieces mid-word.
        lead = 0.8
        leveller = Leveller()  # same loudness whichever voice spoke
        held = bytearray()  # the first bit of sound, collected before playing starts
        started_at = None  # the clock starts when the first sound is sent, not before the voice arrives
        board_end = [0.0]  # when the board will have played all the sound sent so far
        timer = timing.current.get() if answer else None

        async def begin() -> int:
            nonlocal seq
            wait = self.sound_until - time.monotonic()
            if wait > 0:  # let a sound effect finish rather than cut it off
                await asyncio.sleep(min(wait, 2.0))
            self.seq = (self.seq + 1) % 256
            seq = self.seq
            self.playback_done.clear()
            self.barge_buf, self.barge_voiced = [], 0.0
            if not answer:
                self.interim_heard = True
            await self.set_state("speaking")
            await self.send_json({"type": "audio_start", "seq": seq, "rate": SR, "text": text_of()})
            if answer:
                self.speaking_text, self.speak_started, self.speak_total_s = text_of(), None, 0.0
            return seq

        async def send(pcm: bytes, final: bool = False) -> None:
            nonlocal sent, started_at
            if started_at is None:
                held.extend(pcm)
                if len(held) < BYTES_PER_S * hold_s and not final:
                    return  # collect a little first, so a slow start doesn't stutter
                if not held:
                    return
                pcm, started_at = bytes(held), time.monotonic()
                await begin()
                if answer:
                    self.speak_started = started_at
                if timer:
                    # The board plays as soon as this arrives (a few tens of ms over Wi-Fi).
                    timer.mark("first_audio", started_at)
                    self.hub.finish_timing(timer)
            for i in range(0, len(pcm), 3200):  # 100 ms frames
                part = pcm[i:i + 3200]
                # When the board will have played everything sent so far. After a gap (the voice was
                # slow to arrive) it restarts from now: sending the backlog all at once would overflow
                # the board, which drops pieces and sounds rushed.
                now = time.monotonic()
                if board_end[0] < now:
                    if sent and gaps is not None:
                        gaps.gaps += 1  # the sound ran out mid-answer: a pause the listener can hear
                    board_end[0] = now
                if board_end[0] - now > lead:
                    await asyncio.sleep(board_end[0] - now - lead)
                await self.send_audio(seq, part)
                board_end[0] += len(part) / BYTES_PER_S
                sent += len(part)
                if answer:
                    self.speaking_text = text_of()
                    self.speak_total_s = sent / BYTES_PER_S

        try:
            if timer and gaps is None:
                timer.mark("tts_sent")
            try:
                async for chunk in pcm_iter:
                    if timer and gaps is None:
                        timer.mark("tts_first_byte")
                    await send(leveller.process(chunk))
            finally:
                if hasattr(pcm_iter, "aclose"):
                    await pcm_iter.aclose()  # cut off: close the voice connection now, not later
            # A quarter second of silence at the end, so the last word isn't clipped by the speaker.
            await send(leveller.flush() + b"\0" * int(BYTES_PER_S * 0.25), final=True)
            t0 = started_at or t0
            if started_at is not None:
                self.hub.record("voice", engine=engine(), to=self.role,
                                volume=self.hub.brain.volume, peak_in_db=peak_db(leveller.peak_in),
                                peak_out_db=peak_db(leveller.peak_out),
                                dropped_on_board=self.info.get("dropped_spk"),
                                **({"gaps": gaps.gaps} if gaps is not None else {}))
                if timer and gaps is not None:
                    timing.note("gaps", gaps.gaps)
        except TTSUnavailable as e:
            log.warning("no TTS: %s", e)
            if seq is None:
                await begin()
            text = text_of()
            await self.send_json({"type": "say", "seq": seq, "text": text})
            if self.role == "device":
                await self.earcon("error")
            sent = int(len(text) / 14 * BYTES_PER_S)  # rough speaking time for the browser voice
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("speaking failed")
        if seq is None:  # nothing to say after all
            await self.set_state(after if after != "idle" else "idle")
            return
        await self.send_json({"type": "audio_end", "seq": seq, "bytes": sent})
        remaining = max(0.0, sent / BYTES_PER_S - (time.monotonic() - t0))
        try:
            await asyncio.wait_for(self.playback_done.wait(), timeout=remaining + 4.0)
        except asyncio.TimeoutError:
            pass
        self.quiet_until = time.time() + 1.0  # the last of Buddy's voice is still in the room
        self.hub.last_spoke_at = time.time()
        if then_listen_of() and self.hands_free:
            # No look-back here: the moment before is Buddy's own voice, which made it think you'd
            # already spoken and answer itself. Give them a bit longer to start instead.
            self.asked_text, self.asked_at = text_of(), time.time()
            # No wake noise here: the light shows it's listening. A noise after every answer was the annoying part.
            await self.start_listening(earcon=False, no_speech_s=8.0, ignore_s=0.35)
            self.follow_up = "question" if text_of().rstrip().endswith("?") else "after"
        else:
            await self.set_state(after)  # "thinking" after a "one sec" line: the answer is on its way

    def _saying_own_name(self) -> bool:
        """Is Buddy saying its own name (or "buddy") right about now? Then that "hey buddy" was itself."""
        text, started = self.speaking_text, self.speak_started
        if not text:
            return False
        name = re.escape(str(self.hub.settings["assistant_name"]).lower())
        spots = [m.start() for m in re.finditer(rf"\b(buddy|{name})\b", text.lower())]
        if not spots:
            return False
        if started is None:
            return any(i < 60 for i in spots)
        total = max(self.speak_total_s, len(text) / 14.0)
        at = int(len(text) * min(1.0, max(0.0, time.monotonic() - started - 0.3) / total))
        return any(abs(i - at) < 45 for i in spots)  # within about 3 seconds

    def _where_we_got_to(self) -> None:
        """Cut off mid-answer: remember what was being said (to tell its echo from their words) and
        what was still to come (for "carry on")."""
        text, started = self.speaking_text, self.speak_started
        if not text or self.state != "speaking":
            return
        self.interrupted_text, self.interrupted_at = text, time.time()
        if started is None:
            self.hub.conv.interrupted = text  # cut off before it began: all of it is still to come
            return
        total = max(self.speak_total_s, len(text) / 14.0)  # ~14 characters a second, if still arriving
        played = max(0.0, time.monotonic() - started - 0.3)
        upto = int(len(text) * min(1.0, played / total))
        # Back up to the start of the sentence being said, so "carry on" picks up cleanly.
        starts = [0] + [m.end() for m in re.finditer(r"[.!?]\s+", text)]
        start = max(i for i in starts if i <= upto) if upto < len(text) else len(text)
        self.hub.conv.interrupted = text[start:].strip()

    async def stop_speaking(self) -> None:
        self._where_we_got_to()
        # Stop the sound, the answer still being written, and the voice still being made.
        for task in (self.speak_task, self.interim_task, self.reply_task):
            if task and not task.done():
                task.cancel()
        await self.send_json({"type": "stop_audio", "seq": self.seq})
        self.seq = (self.seq + 1) % 256  # any frames still in flight now carry a stale seq
        await self.set_state("idle")

    # ---------- control messages ----------
    async def on_message(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "hello":
            self.info = {k: v for k, v in msg.items() if k != "type"}
            self.hub.check_board_limits(self, None)
            await self.hub.greet(self)
            if msg.get("wifi_join"):
                self.hub._soon(self.hub.wifi_join_result(self, msg))
        elif t == "wifi_list":
            self.hub.wifi_list_arrived(msg)
        elif t == "sd_test":
            self.hub.sd_test_arrived(msg)
        elif t == "stats":
            prev = dict(self.info)
            self.info.update({k: v for k, v in msg.items() if k != "type"})
            self.hub.check_board_limits(self, prev)
            await self.hub.broadcast_ui({"type": "event", "kind": "device", "session": self.id, "info": self.info})
        elif t == "playback_done":
            if msg.get("seq") in (None, self.seq):
                self.playback_done.set()
        elif t == "audio_mode":
            self.hands_free = bool(msg.get("on"))
            if not self.hands_free and self.state == "listening" and not self.ptt:
                self.state = "idle"
        elif t in ("button", "stop_speaking") and self.hub.calls.current is not None:
            await self.hub.calls.hang_up()  # the button (or Stop on the page) ends a phone call
        elif t == "ptt_start" or (t == "button" and self.state in ("idle",)):
            if self.state == "speaking":
                await self.stop_speaking()
            await self.start_listening(earcon=True, ptt=(t == "ptt_start"), no_speech_s=8.0)
        elif t == "ptt_end":
            await self.end_ptt()
        elif t == "button":
            if self.state == "speaking":
                await self.stop_speaking()
        elif t == "mic_test":
            await self.hub.mic_test(self, bool(msg.get("on")), msg.get("target") or "me", msg.get("enroll") or "",
                                    msg.get("mode") or "")
        elif t == "text":
            text = (msg.get("text") or "").strip()
            if text:
                if self.state == "speaking":
                    await self.stop_speaking()
                asyncio.create_task(self.hub.process_text(self, text))
        elif t == "stop_speaking":
            await self.stop_speaking()
        elif t == "alarm_fired":
            await self.hub.alarm_fired(self, msg.get("id"), msg.get("kind"))
        elif t == "alarm_stopped":
            await self.hub.alarm_stopped(self, msg.get("id"), msg.get("reason", "button"))


class Hub:
    def __init__(self, settings: Settings, http=None, claude_http=None, stt=None):
        self.settings = settings
        d = settings.data_dir
        self.llm = ClaudeLLM(settings, claude_http)  # Buddy's brain
        self.judge = ContextJudge(settings, self.llm)  # is room talk meant for Buddy? (rules, then a quick check)
        self.stt = stt or LocalSTT(settings)
        self.voiceid = VoiceID(settings.data_dir)  # knows who is speaking
        self.asked_who: dict | None = None  # asked a new voice "who's this?": their held answer and voice
        self.confirm_who: dict | None = None  # a new name heard: "did I get that right?" before saving it
        self.last_who: dict = {}  # the last sentence's voice: who Buddy took it for, its voiceprint, when
        self.last_learnt: dict = {}  # the last voiceprint added while talking (taken back if it was wrong)
        self.learnt_today: dict[str, int] = {}  # "name day" -> voiceprints added while talking that day
        self.greeted: dict[str, float] = {}  # name -> when Buddy last said hello to them
        self.heard: dict[str, float] = {}  # name -> when Buddy last heard their voice
        self.awake = True  # "off" sets this to False until the next "hey buddy"
        self.startup_played: dict[str, float] = {}
        self.warmed = False  # the day's warm-up has run since Buddy started (see warm_up_day)
        self.warming = False
        self.reported: list[str] = []  # online results already told (never twice)
        self.failures_told: dict[str, str] = {}  # job kind/topic -> day: a failure is mentioned once a day at most
        self.last_user_at = 0.0  # when someone last said something to Buddy
        self.weather_ready: tuple[float, str] = (0.0, "")  # (when, the spoken report), ready before you ask  # board name -> when it switched on (sound played once)
        self.device_gone_at: dict[str, float] = {}
        self.ring_started: dict = {}  # alarm id -> when it started ringing
        self.timed_out: set = set()  # alarms this server stopped because nobody answered  # desk unit name -> when it last disconnected
        self.last_spoke_at = 0.0
        self.tts = TTSRouter(settings, ElevenLabsTTS(settings, http))
        self.weather = Weather(settings, http)
        self.alarms = AlarmStore(d / "alarms.json", settings["timezone"])
        self.memory = MemoryStore(d / "memory.json")
        self.memory_mgr = MemoryManager(self.memory, self.llm, settings)
        self.contacts = ContactBook(d / "contacts.json")
        self.memory_mgr.contacts = self.contacts
        self.brain = Brain(settings, self.llm, self.alarms, self.memory, self.memory_mgr, self.weather)
        self.brain.contacts = self.contacts
        self.line = TwilioLine(settings)
        self.brain.messenger = Messenger(settings, line=self.line)
        self.calls = Calls(self, self.line)
        self.asked_for_me_at = 0.0
        self.music = MusicPlayer(settings, self)  # the music folder, through Buddy's own speaker
        self.brain.music = self.music
        self.sounds = AlarmSounds(settings)  # your own alarm sounds
        self.study = StudyStore(d)  # Study Buddy: lessons, notes and questions per person
        self.study_worker = StudyWorker(self.study, self.stt, self.llm)
        self.study_worker.cloud = self.study_cloud
        self.study_worker.teachers = VoiceID(d / "study" / "teachers", share=self.voiceid)  # teachers' voices
        from .practice import Practice
        self.practice = Practice(self.study.dir)  # "Start revising": questions that fit each person
        self.brain.study = (self.study, self.practice)  # so Buddy can say how revising is going
        self.brain.study_cloud = self.study_cloud
        self.brain.insight = self.insight  # so Buddy can say how it's doing (get_settings)
        self.brain.wifi = self  # so Buddy can change the desk unit's Wi-Fi when asked
        from .online import OnlineAgent
        self.online = OnlineAgent(settings, self.brain.llm)
        self.online.say = self.online_say
        self.online.report = self.online_report
        self.online.check_in = self.online_checkin
        from .logins import LoginStore
        self.logins = LoginStore(settings.data_dir)
        self.online.logins = self.logins
        self.online.on_busy = lambda on: self._soon(self.broadcast({"type": "working", "on": on}, role="device"))
        self.brain.online = self.online
        self.brain.on_missed = lambda: self._soon(self.broadcast({"type": "missed", "on": bool(self.brain.missed)},
                                                                 role="device"))
        self.brain.refresh_homework = self._refresh_homework
        self.last_scan: list[dict] = []
        self.wifi_current = ""
        self._wifi_wait: asyncio.Future | None = None
        self._sd_wait: asyncio.Future | None = None
        self.trouble: collections.deque = collections.deque(maxlen=50)  # (when, "not_heard" | "repeat")
        self.offered: dict[str, float] = {}  # kind of help -> when Buddy last offered it
        self.brain.sounds = self.sounds
        # The conversation so far, kept on disk: a restart (Update Buddy) mid-conversation doesn't make it forget.
        self.conv = Conversation.load(settings.data_dir / "conversation.json")
        self.judge.conversation = lambda: self.conv.recent_lines(6)
        self.sessions: dict[str, Session] = {}
        self.fired_cache: dict[str, Alarm] = {}
        self.ui_fired: set[tuple[str, int]] = set()
        self.log: collections.deque = collections.deque(maxlen=200)
        self.tasks: list[asyncio.Task] = []
        self.alarms.on_change(lambda: self._soon(self.push_schedule()))
        self.memory.on_change(lambda: self._soon(self.broadcast_ui({"type": "event", "kind": "memory"})))
        settings.on_change(self._settings_changed)

    def _soon(self, coro) -> None:
        try:
            asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()

    def _settings_changed(self, changes: dict) -> None:
        if "timezone" in changes:
            self.alarms.set_timezone(changes["timezone"])
        if "music_folder" in changes:
            self._soon(self.music.scan())
        if "volume" in changes:
            self.brain.volume = clamp(changes["volume"])
            self._soon(self.broadcast({"type": "volume", "level": self.brain.volume}, role="device"))
        if {"strip_leds", "strip_brightness"} & changes.keys():
            self._soon(self.broadcast({"type": "strip", "leds": int(self.settings["strip_leds"]),
                                       "brightness": int(self.settings["strip_brightness"])}, role="device"))
        if "echo_cancel" in changes:
            self._soon(self.broadcast({"type": "aec", "on": bool(changes["echo_cancel"])}, role="device"))
        if "heartbeat_light" in changes:
            self._soon(self.broadcast({"type": "heartbeat", "on": bool(changes["heartbeat_light"])}, role="device"))
        if "device_mic_shift" in changes:
            self._soon(self.broadcast({"type": "mic_gain", "shift": int(changes["device_mic_shift"])}, role="device"))
        self._soon(self.broadcast_ui({"type": "event", "kind": "settings"}))

    # ---------- lifecycle ----------
    async def start(self) -> None:
        asyncio.create_task(self.music.start())
        self.tasks.append(asyncio.create_task(self._morning_loop()))
        self.tasks.append(asyncio.create_task(self._scheduler()))
        self.tasks.append(asyncio.create_task(self._housekeeping()))
        self.tasks.append(asyncio.create_task(self._inbox_loop()))
        self.tasks.append(asyncio.create_task(self.calls.warm_up()))
        if hasattr(self.stt, "warm"):
            asyncio.create_task(asyncio.to_thread(self.stt.warm))
        asyncio.create_task(asyncio.to_thread(self.voiceid.warm))
        asyncio.create_task(self.tts.eleven.refresh_quota())
        asyncio.create_task(self.weather.fetch())
        self.study_worker.start()
        if not self.settings["memory_sorted"]:
            asyncio.create_task(self._sort_memory_once())

    async def _sort_memory_once(self) -> None:
        """Dec 2026: the first time, every memory gets its category, and contact details go to Contacts (Haiku)."""
        if not getattr(self.llm, "ready", lambda: True)() or not len(self.memory):
            return
        r = await self.memory_mgr.sort()
        if "error" not in r:
            self.settings.update({"memory_sorted": True})
            log.info("memory sorted: %s", r)

    def study_cloud(self) -> tuple[str, str] | None:
        """(Study Buddy website, sync key) once Buddy is connected to it, else None."""
        key = self.settings.secret("STUDY_SYNC_KEY")
        url = (self.settings["study_cloud_url"] or "").strip()
        return (url, key) if key and url.startswith("http") else None

    async def stop(self) -> None:
        await self.music.stop()
        await self.calls.close()
        for t in self.tasks:
            t.cancel()

    def add(self, s: Session) -> None:
        self.sessions[s.id] = s

    def remove(self, s: Session) -> None:
        self.sessions.pop(s.id, None)
        for x in self.sessions.values():  # a closed Mic test page stops its test
            if x.mic_test_viewer is s:
                x.mic_test, x.mic_test_viewer = False, None
        for t in (s.worker, s.speak_task):
            if t and not t.done():
                t.cancel()
        s._drop_live()

    def check_board_limits(self, s: Session, prev: dict | None) -> None:
        """Warn (log, Activity log, /api/status) when the desk unit gets close to its memory, CPU or storage limits."""
        warnings = board_limits.check(s.info, prev)
        old = [w["what"] for w in s.info.get("warnings", [])]
        s.info["warnings"] = warnings
        new = [w["what"] for w in warnings]
        if new and new != old:
            for w in warnings:
                log.warning("board limits: %s -> %s", w["what"], w["fix"])
            self.record("board_limits", device=s.name, warnings=warnings)

    def board_health(self) -> dict:
        devs = self.devices()
        if not devs:
            return {"ok": False, "devices": [], "hint": "No desk unit is connected."}
        out = [{"name": s.name, "fw": s.info.get("fw"), "measured": board_limits.summary(s.info),
                "warnings": s.info.get("warnings", [])} for s in devs]
        return {"ok": not any(d["warnings"] for d in out), "devices": out}

    def devices(self) -> list[Session]:
        return [s for s in self.sessions.values() if s.role == "device"]

    async def broadcast(self, msg: dict, role: str | None = None, exclude: Session | None = None) -> None:
        for s in list(self.sessions.values()):
            if s is not exclude and (role is None or s.role == role):
                await s.send_json(msg)

    async def broadcast_ui(self, msg: dict, exclude: Session | None = None) -> None:
        await self.broadcast(msg, role="ui", exclude=exclude)

    def record(self, event: str, **data) -> None:
        entry = {"t": time.time(), "event": event, **data}
        self.log.append(entry)
        self._soon(self.broadcast_ui({"type": "event", "kind": "log", "entry": entry}))

    async def greet(self, s: Session) -> None:
        await s.send_json({"type": "hello_ack", "server_time": int(time.time()), "volume": self.brain.volume,
                           "name": self.settings["assistant_name"], "session": s.id,
                           "mic_shift": int(self.settings["device_mic_shift"]),
                           "strip_leds": int(self.settings["strip_leds"]),
                           "strip_brightness": int(self.settings["strip_brightness"]),
                           "heartbeat": bool(self.settings.get("heartbeat_light", True))})
        if s.role == "device":
            await s.send_json({"type": "aec", "on": bool(self.settings.get("echo_cancel", True))})
            await s.send_json({"type": "working", "on": self.online.busy})
            await s.send_json({"type": "missed", "on": bool(self.brain.missed)})
            await self.push_schedule(s)
            if self.should_play_startup(s):
                await s.play_startup_sound()
            if self.needs_warm_up(s):
                self._soon(self.warm_up_day(s))
        self.record("connect", session=s.id, role=s.role, info=s.info)

    def needs_warm_up(self, s: Session) -> bool:
        """The first switch-on of the day, or the first board to connect since Buddy (re)started."""
        if self.warming:
            return False
        if not self.warmed:
            return True
        today = self.brain.now().date().isoformat()
        return self.just_switched_on(s) and self._morning_state().get("warm_day") != today

    async def warm_up_day(self, s: Session) -> dict:
        """Get everything ready while the light fades yellow: the weather (today's report, and the whole
        forecast cached), and the connections to Claude and the voice. Then the first questions of
        the day are answered quickly. Takes as long as it needs, up to WARM_UP_MAX_S."""
        self.warming = True
        start = time.monotonic()
        results: dict[str, str] = {}
        try:
            # Its own light switch (like "working"), not a state: "hey buddy" still works while it runs.
            await s.send_json({"type": "warming", "on": True})

            async def step(name: str, work) -> None:
                try:
                    out = await asyncio.wait_for(work, WARM_UP_MAX_S)
                    results[name] = "ok" if out is not False else "not ready"
                except Exception as e:  # noqa: BLE001 - one part failing mustn't stop the rest
                    results[name] = f"failed: {e}"[:120]

            async def weather() -> bool:
                await self.prepare_weather()
                return time.time() - self.weather_ready[0] < 60

            async def voice() -> bool:
                eleven = getattr(self.tts, "eleven", None)
                if eleven is None or not self.settings.secret("ELEVENLABS_API_KEY"):
                    return True  # not used: the Mac's own voice needs no connection
                await eleven.refresh_quota()
                return eleven.quota_status == 200

            await asyncio.gather(step("weather", weather()), step("claude", self.llm.warm()),
                                 step("voice", voice()))
            left = WARM_UP_MIN_S - (time.monotonic() - start)
            if left > 0:
                await asyncio.sleep(left)  # at least one slow fade, so it doesn't just flicker
        finally:
            self.warming, self.warmed = False, True
            await s.send_json({"type": "warming", "on": False})
        state = self._morning_state()
        state["warm_day"] = self.brain.now().date().isoformat()
        self._save_morning(state)
        took = round(time.monotonic() - start, 1)
        self.record("warm_up", seconds=took, **results)
        log.info("warm-up done in %.1f s: %s", took, results)
        return results

    async def mic_test(self, viewer: Session, on: bool, target: str, enroll: str = "", mode: str = "") -> None:
        """Start or stop the live mic test. target: "me" (this browser) or a desk unit's session id.
        enroll: a name, to add everything said to that person's voice (the Your voice tab)."""
        for x in self.sessions.values():  # only one test at a time, per viewer
            if x.mic_test_viewer is viewer:
                x.mic_test, x.mic_test_viewer, x.enroll_name, x.enroll_mode = False, None, "", ""
        if not on:
            return
        who = viewer if target == "me" else self.sessions.get(target)
        if who is None:
            await viewer.send_json({"type": "event", "kind": "mic_test", "error": "That mic isn't connected."})
            return
        who.mic_test, who.mic_test_viewer = True, viewer
        who.enroll_name = " ".join(str(enroll or "").split())[:40]
        who.enroll_mode = "name" if mode == "name" else ""
        who.mic_test_until = time.time() + 300  # switches itself off after 5 minutes
        who.mt_buf, who.mt_silence, who.mt_peak, who.mt_clipped = [], 0, 0.0, 0
        self.record("mic_test", target=who.id)

    def should_play_startup(self, s: Session) -> bool:
        """Once per switch-on: reconnecting a few times while starting up stays quiet."""
        if not self.just_switched_on(s):
            return False
        booted = time.time() - float(s.info.get("uptime") or 0)
        last = self.startup_played.get(s.name)
        if last is None or abs(booted - last) > 20:
            self.startup_played[s.name] = booted
            return True
        return False

    def just_switched_on(self, s: Session) -> bool:
        """Plugged in, rather than a quick Wi-Fi reconnect. Newer board software says how long
        it's been on; older software doesn't, so then it counts as on if it was gone a minute."""
        uptime = s.info.get("uptime")
        if uptime is not None:
            return float(uptime) < 60
        gone = self.device_gone_at.get(s.name)
        return gone is None or time.time() - gone > 60

    def device_left(self, s: Session) -> None:
        if s.role == "device":
            self.device_gone_at[s.name] = time.time()

    async def push_schedule(self, only: Session | None = None) -> None:
        msg = {"type": "alarms", "server_time": int(time.time()), "fires": self.alarms.device_schedule()}
        for s in ([only] if only else self.devices()):
            await s.send_json(msg)
        if not only:
            await self.broadcast_ui({"type": "event", "kind": "alarms"})

    # ---------- the pipeline ----------
    def room_listening_active(self) -> bool:
        return self.awake and bool(self.settings["room_listening_on"]) and self.stt.available()

    def set_awake(self, on: bool) -> None:
        if on != self.awake:
            self.awake = on
            self.record("awake" if on else "asleep")
            self._soon(self.broadcast_ui({"type": "event", "kind": "settings"}))

    async def _learn_voice(self, who: dict) -> None:
        """Learning as people talk: someone still being learnt gets every sentence added until Buddy has
        enough to name them; someone it knows well gets clear matches added, so it keeps up with their
        voice (a cold, a new mic...). Also notes who's around."""
        if not who:
            return
        name = who.get("name") or who.get("learning")
        if name:
            self.heard[name] = time.time()
        v = who.get("print")
        self.last_who = {"name": name or "", "print": v, "seconds": float(who.get("seconds", 0)), "at": time.time()}
        if v is None or not self.settings["voice_learn_on"]:
            return
        # Learn only from clean sentences: enough talking in it, and clearly closer to one person than to
        # anyone else (a muddle of two voices, or the TV, would blur everyone's voiceprint). At most
        # VOICE_LEARN_PER_DAY a day each, so one long chat can't swamp the rest.
        clean = float(who.get("speech_s", who.get("seconds", 0))) >= 1.5 and float(who.get("margin", 1.0)) >= 0.1
        if not clean:
            return
        thr = float(self.settings["voice_id_threshold"])
        score = float(who.get("score", 0))
        if who.get("name") and score >= thr:
            self.last_sure = (who["name"], time.time())
        sure_name, sure_at = getattr(self, "last_sure", ("", 0.0))
        # Mid-conversation with someone it was sure about: a so-so match to the same person is them
        # too (the voice changes a bit: tired, quieter, further away). Learning from these is what
        # makes it better at recognising them.
        if (not who.get("name") and sure_name and who.get("best") == sure_name and score >= thr - 0.15
                and time.time() - sure_at < 180):
            who["name"], name = sure_name, sure_name
            self.last_sure = (sure_name, time.time())
            self.record("voice_kept_up", name=sure_name, score=round(score, 2))
            await self._learn_print(name, v, float(who.get("seconds", 0)))
            return
        if who.get("learning") or (who.get("name") and score >= thr + 0.05):
            was = self.voiceid.trusted(name, float(self.settings["voice_trust_seconds"]))
            await self._learn_print(name, v, float(who.get("seconds", 0)))
            if not was and self.voiceid.trusted(name, float(self.settings["voice_trust_seconds"])):
                self.record("voice_now_known", name=name)

    async def _learn_print(self, name: str, v, seconds: float) -> None:
        key = f"{name} {time.strftime('%Y-%m-%d')}"
        if self.learnt_today.get(key, 0) >= VOICE_LEARN_PER_DAY:
            return
        self.learnt_today = {k: n for k, n in self.learnt_today.items() if k.endswith(key[-10:])}
        self.learnt_today[key] = self.learnt_today.get(key, 0) + 1
        await asyncio.to_thread(self.voiceid.add_print, name, v, seconds)
        self.last_learnt = {"name": name, "seconds": seconds, "at": time.time()}

    def _log_voice(self, who: dict) -> None:
        """Every match score, kept in data/voice_scores.jsonl, to see how well it's telling voices apart."""
        if not who or "score" not in who:
            return
        row = {"t": round(time.time()), "name": who.get("name", ""), "best": who.get("best", ""),
               "score": who.get("score"), "second": who.get("second", ""), "margin": who.get("margin"),
               "learning": who.get("learning", ""), "speech_s": who.get("speech_s")}
        self.record("voice_id", **row)
        path = self.settings.data_dir / "voice_scores.jsonl"
        try:
            with path.open("a") as f:
                f.write(json.dumps(row) + "\n")
            if path.stat().st_size > 1_000_000:  # about 8,000 sentences: keep the newest half
                lines = path.read_text().splitlines()
                path.write_text("\n".join(lines[len(lines) // 2:]) + "\n")
        except OSError:
            pass

    def present(self, minutes: float = 15) -> list[str]:
        """People whose voices Buddy heard in the last few minutes."""
        cutoff = time.time() - minutes * 60
        return [n for n, t in sorted(self.heard.items(), key=lambda x: -x[1]) if t >= cutoff]

    async def who_spoke(self, audio: np.ndarray) -> dict:
        """{"name": ..., "score": ...} for whoever said this ("" if unknown); {} when voice ID is off."""
        if not self.settings["voice_id_on"] or not self.voiceid.people or not self.voiceid.installed():
            return {}
        try:
            who = await asyncio.to_thread(self.voiceid.identify, audio, float(self.settings["voice_id_threshold"]),
                                          float(self.settings["voice_trust_seconds"]))
            self._log_voice(who)
            return who
        except Exception as e:  # noqa: BLE001 - never let this stop an answer
            log.info("voice ID skipped: %s", e)
            return {}

    async def process_audio(self, s: Session, audio: np.ndarray, speech_s: float, silent: str | None = None,
                            mentioned: bool = False, timer: "timing.TurnTimer | None" = None,
                            early: "asyncio.Task | None" = None, follow_up: str = "") -> None:
        if timer:
            timing.current.set(timer)  # every stage of this turn marks its time on it
        t0 = time.monotonic()
        who_task = asyncio.create_task(self.who_spoke(audio))  # alongside the transcribing: no extra wait
        try:
            try:
                # Started at the first pause (and they didn't carry on): usually done already.
                text = await early if early is not None else await self.stt.transcribe(audio, "", speech_s)
                if early is not None:
                    timing.note("early_transcript", True)
            except asyncio.CancelledError:
                text = await self.stt.transcribe(audio, "", speech_s)
        except STTError as e:
            log.warning("STT failed: %s", e)
            self.record("error", where="stt", error=str(e))
            if silent:
                await s.set_state("idle")
                return
            await self.announce(s, str(e) if "Update Buddy" in str(e) else "Hmm, I didn't quite get that. Say it again for me?")
            return
        stt_ms = int((time.monotonic() - t0) * 1000)
        timing.mark("stt_done")
        s.speaker = await who_task
        s.turn_audio = audio
        await self._learn_voice(s.speaker)
        asked = getattr(s, "asked_text", "")
        if asked and time.time() - getattr(s, "asked_at", 0) < 15 and text.strip():
            cleaned = intents.strip_echo(text, asked)  # the tail of Buddy's own question, heard back
            s.asked_text = ""
            if cleaned != text:
                self.record("echo_removed", heard=text, kept=cleaned)
                text = cleaned
                if not text.strip():
                    await s.set_state("idle")
                    return
        if s.interrupted_text and time.time() - s.interrupted_at < 20 and text.strip():
            cleaned = intents.strip_echo(text, s.interrupted_text)
            if cleaned != text:
                self.record("echo_removed", heard=text, kept=cleaned)
                text = cleaned
            s.interrupted_text = ""
        # How loud it was and what came out: shows a too-quiet (or clipping) mic in the Activity tab.
        if len(audio):
            peak = float(np.abs(audio.astype(np.int32)).max())
            spelling = (self.conv.pending or {}).get("intent") == "wifi_pass"
            self.record("capture", session=s.id, heard="(hidden)" if spelling else text, speech_s=round(speech_s, 2),
                        loudest_db=round(20 * np.log10(max(peak, 1.0) / 32768), 1),
                        level_db=round(rms_dbfs(audio), 1), clipped=bool(peak >= 32000), mode=silent or "normal",
                        **({"speaker": s.speaker.get("name") or (f"{s.speaker['learning']} (still learning)"
                                                                 if s.speaker.get("learning") else "unknown"),
                            "voice_score": s.speaker.get("score")} if s.speaker else {}))
        if silent == "wake":
            # A soft "hey buddy" out of nowhere. If the words are clearly something else, ignore it;
            # if they're unclear, wake up anyway to be sure.
            words = text.lower().split()
            starts_buddy = intents.has_wake(text) or any(w.startswith(("budd", "bod", "bud")) for w in words[:3])
            if not starts_buddy:
                # Not clearly "hey buddy": stay quiet unless the words were plainly said to Buddy.
                self.judge.hear(text)
                for_buddy = bool(words) and await self.judge.is_for_buddy(
                    text, True, self.conv.last_reply,
                    time.time() - self.last_spoke_at if self.last_spoke_at else 1e9)
                if not for_buddy:
                    self.record("wake_rejected", session=s.id, heard=text, how=self.judge.last_how)
                    await self.note(s, f'Heard "{text}", but it didn\'t sound like it was for me.')
                    await s.set_state("idle")
                    return
            self.record("wake_verified", session=s.id, heard=text)
            if starts_buddy:
                # Dec 2026: an unsure "hey buddy" (most evenings: a tired voice, the TV) was listened to in
                # silence and answered with no wake noise at all. The words say "hey buddy": make the noise now.
                await s.wake_sound_once()
            await self._accept(s, text, stt_ms)
            return
        if silent in ("context", "room"):
            if not text.strip():
                await s.set_state("idle")
                return
            self.judge.hear(text)
            since = time.time() - self.last_spoke_at if self.last_spoke_at else 1e9
            for_buddy = await self.judge.is_for_buddy(text, mentioned, self.conv.last_reply, since)
            self.record("heard", session=s.id, heard=text, for_buddy=for_buddy, how=self.judge.last_how,
                        stt_ms=stt_ms)
            if not for_buddy:
                await self.note(s, f'Heard "{text}" and decided it wasn\'t for me.')
                await s.set_state("idle")
                return
            if silent == "context" and mentioned:
                await s.wake_sound_once()  # "hey buddy" in a room that wasn't quiet: still gets its noise
            await self._accept(s, text, stt_ms)
            return
        if not text.strip() and speech_s >= 0.3:
            text = await self._second_listen(audio, speech_s)  # louder, trimmed: often enough
        if not text.strip():
            self.record("nothing_heard", session=s.id, speech_s=round(speech_s, 2))
            self.trouble.append((time.time(), "not_heard"))
            if speech_s >= 0.3:
                await self.note(s, "Heard you talking but couldn't make out any words"
                                   + (", so I'm still listening." if speech_s >= 0.6 and not s.relistened else "."))
            if speech_s >= 0.6 and not s.relistened:
                # Someone said something we couldn't make out: no apology, just keep listening
                # (the light stays on) so they can say it again without "hey buddy".
                s.relistened = True
                await s.start_listening(earcon=False, no_speech_s=6.0)
                return
            s.relistened = False
            if s.woken:  # the "didn't hear anything" sound only after "hey buddy", never mid-conversation
                await s.earcon("nospeech")
            await s.set_state("idle")
            return
        s.relistened = False
        if not intents.strip_wake(text):  # just "hey buddy" and a pause: wait for the question
            await s.start_listening(earcon=False, no_speech_s=6.0)
            return
        await self.respond(s, text, stt_ms=stt_ms, judge=self._start_judge(text, follow_up))

    JUDGE_MIN_WORDS = 7  # after "hey buddy": shorter than this is plainly for Buddy ("what's the weather")

    def _start_judge(self, text: str, follow_up: bool) -> "asyncio.Task | None":
        """Was this said to Buddy, or to someone else? Checked (by Sonnet) at the same time as the answer is worked
        out, so it costs no extra wait; the answer is dropped if it wasn't. Dec 2026: "Hey buddy. Oh my god, you went
        to Barcelona?" (to a friend) got answered, and "maybe a bit less, like..." (to Buddy) got ignored."""
        if self.conv.pending:
            return None  # Buddy or a job is waiting on an answer: that's always for it (the LTA username)
        rest = intents.strip_wake(text).strip()
        if not rest or intents.is_off(rest):
            return None
        if follow_up and not intents.has_wake(text):
            if self.conv.last_reply.rstrip().endswith("?") and looks_like_answer(rest):
                return None  # plainly the answer to its question ("Yes.", "Half seven.")
            if len(rest.split()) >= 3 and (_TELLING.search(rest) or intents.match(rest, self.brain.now())):
                return None  # "can you turn it up", "what's the weather": something Buddy does, so don't wait
            # Anything else is checked too: Dec 2026, after "What time should I set it for?", "Okay. I know" and
            # "What's up?" (said to their mum) both got answered.
        elif len(rest.split()) < self.JUDGE_MIN_WORDS or plainly_a_request(rest):
            return None  # "hey buddy" and then a question or an instruction: that's for Buddy
        self.judge.hear(text)
        since = 0 if follow_up else (time.time() - self.last_spoke_at if self.last_spoke_at else 1e9)
        return asyncio.create_task(self.judge.addressed(text, self.conv.last_reply, since))

    def _undo_turn(self, text: str, reply: "Reply") -> None:
        """Take a turn back out of the conversation (it turned out not to be for Buddy)."""
        h = self.conv.history
        for role, content in (("assistant", reply.text), ("user", text)):
            for i in range(len(h) - 1, max(-1, len(h) - 4), -1):
                said = h[i]["content"]
                if h[i]["role"] == role and (said == content or role == "user" and said and said in content):
                    # (the brain keeps the user's words without "hey buddy", so look for them inside what was heard)
                    del h[i]
                    break
        self.conv.save()

    async def _second_listen(self, audio: np.ndarray, speech_s: float) -> str:
        """Speech was heard but no words came out: try again with the quiet start and end trimmed
        off and the level brought up, which is often all the ears needed."""
        x = audio.astype(np.float64)
        frame = SR // 50  # 20 ms
        n = len(x) // frame
        if n < 5:
            return ""
        rms = np.sqrt(np.mean(x[: n * frame].reshape(n, frame) ** 2, axis=1))
        loud = np.where(rms > max(30.0, rms.max() * 0.08))[0]
        if not len(loud):
            return ""
        a, b = max(0, loud[0] - 10) * frame, min(n, loud[-1] + 15) * frame  # keep 0.2 s before, 0.3 s after
        x = x[a:b]
        level = np.sqrt(np.mean(x ** 2)) or 1.0
        x = np.clip(x * min(8.0, (32768 * 10 ** (-20 / 20)) / level), -32000, 32000).astype(np.int16)
        try:
            text = await self.stt.transcribe(x, "", max(speech_s, 0.5))
        except STTError:
            return ""
        if text.strip():
            self.record("heard_on_second_try", heard=text)
        return text

    async def _accept(self, s: Session, text: str, stt_ms: int = 0) -> None:
        """Something heard silently turned out to be for Buddy: light up and answer it."""
        self.set_awake(True)
        await s.set_state("thinking")
        if not intents.strip_wake(text):  # just "hey buddy": now it's sure, so the noise says "go on"
            await s.wake_sound()
            await s.start_listening(earcon=True, no_speech_s=6.0)
            s.woken = True
            return
        # A question that turned out to be for Buddy: just answer it, no noise first.
        await self.respond(s, text, stt_ms=stt_ms)

    def _same_speaker(self) -> str:
        """A short word ("Okay.") is too little to know a voice by. Mid-conversation it's almost always the person
        Buddy was already talking to, so carry their name on (Dec 2026: "Okay." got "unknown voice, staying quiet")."""
        if not self.conv.history or time.time() - self.conv.last_active > 180:
            return ""
        for m in reversed(self.conv.history[-6:]):
            if m["role"] == "user" and m.get("speaker") and m["speaker"] != "unknown voice":
                return m["speaker"]
        return ""

    async def process_text(self, s: Session, text: str) -> None:
        await s.set_state("thinking")
        await self.respond(s, text)

    async def note(self, s: Session, text: str) -> None:
        """A small grey line in the chat explaining why Buddy went quiet (not spoken)."""
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "note", "text": text})

    async def online_say(self, text: str, listen: bool = False) -> None:
        """The online job speaking up: a question for you, or how it went."""
        targets = self.devices() or [x for x in self.sessions.values() if x.role == "ui"]
        if not targets:
            return
        s = targets[0]
        await self._until_awake()  # told "off": nothing until they say "hey buddy" again
        for _ in range(200):  # don't talk over a conversation: wait until Buddy's free (up to a minute)
            if s.state == "idle" and not s.turn_running:
                break
            await asyncio.sleep(0.3)
        if listen:
            self.conv.pending = {"intent": "online_answer"}
        self.conv.add("assistant", text, "(said while doing a job online)")
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant", "text": text})
        await s.speak(text, then_listen=listen)

    async def online_checkin(self, job) -> None:
        """A web job has been going two minutes. Say so and ask; the job is NOT paused and carries on whatever
        the answer (or no answer), unless they say stop."""
        targets = self.devices() or [x for x in self.sessions.values() if x.role == "ui"]
        if not targets:
            return
        s = targets[0]
        await self._until_awake()
        for _ in range(200):  # don't talk over a conversation: wait until Buddy's free (up to a minute)
            if s.state == "idle" and not s.turn_running and not self.conv.pending:
                break
            await asyncio.sleep(0.3)
        if job.status != "working":
            return  # it finished, or it's asking you something itself: nothing to add
        line = (f"I'm still working on this one: {job.short().rstrip('.')}. Do you want me to keep going, or do you "
                "want to take a look? Say stop the task to cancel it.")
        self.conv.pending = {"intent": "online_checkin", "job": job.id}
        self.conv.add("assistant", line, "(said while still doing the job online; it carries on meanwhile)")
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant", "text": line})
        await s.speak(line, then_listen=True)

    # ---------- every morning at 5: homework, weather and term dates, ready before you ask ----------
    def _morning_state(self) -> dict:
        try:
            return json.loads((self.settings.data_dir / "morning.json").read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_morning(self, state: dict) -> None:
        (self.settings.data_dir / "morning.json").write_text(json.dumps(state, indent=2))

    async def _morning_loop(self) -> None:
        """At 5am (or as soon as the Mac is awake after that, if it slept through), once a day."""
        while True:
            try:
                await asyncio.sleep(60)
                now = self.brain.now()
                state = self._morning_state()
                today = now.date().isoformat()
                if now.hour >= 5 and state.get("weather_day") != today:
                    await self.prepare_weather()
                    state = self._morning_state()
                    state["weather_day"] = today
                    self._save_morning(state)
                elif now.hour >= 5 and time.time() - self.weather_ready[0] > 3600:
                    await self.prepare_weather()  # keep it fresh through the day
                busy = self.online.busy or state.get("blocked_day") == today
                if now.hour >= 5 and state.get("homework_day") != today and not busy:
                    from .school_calendar import SchoolCalendar
                    state["homework_day"] = today
                    state["homework_skipped"] = homework_day_skip(now.date(), SchoolCalendar(self.settings.data_dir))
                    self._save_morning(state)
                    if state["homework_skipped"]:
                        self.record("homework_skipped", why=state["homework_skipped"])
                    elif not await self.read_homework(now):
                        # The page has changed or wants signing in again: the step-by-step agent finds its way.
                        self.online.start(self.brain._school_task("homework", ""), today=now.strftime("%A %d %B %Y"),
                                          home=self.settings["location_name"] or "", kind="school_homework",
                                          quiet=True)
                elif (now.hour >= 5 and not busy and state.get("homework_day") == today
                      and self._new_term(state.get("week_on"), now.date(), school_day_only=True)):
                    state["week_on"] = today
                    self._save_morning(state)
                    self.online.start(WEEK_TASK, today=now.strftime("%A %d %B %Y"), kind="school_week", quiet=True)
                elif (now.hour >= 5 and not busy and state.get("homework_day") == today
                      and self._new_term(state.get("calendar_on"), now.date())):
                    state["calendar_on"] = today
                    self._save_morning(state)
                    self.online.start(CALENDAR_TASK, today=now.strftime("%A %d %B %Y"), kind="school_calendar",
                                      quiet=True)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("morning routine failed")

    def _new_term(self, last: str | None, today, school_day_only: bool = False) -> bool:
        """Once a term: never checked, or a term (or half term) has started since the last check."""
        from datetime import date as _date
        from .school_calendar import SchoolCalendar
        cal = SchoolCalendar(self.settings.data_dir)
        if school_day_only and not cal.is_school_day(today):
            return False  # "this week" only means something on a school day
        try:
            when = _date.fromisoformat(last) if last else None
        except ValueError:
            when = None
        return cal.term_started_since(when, today)

    async def read_homework(self, now) -> bool:
        """The 5am homework check, the cheap way: read the homework page straight off, then one Claude call to
        sum it up. False if that didn't work (then the online agent does it step by step)."""
        from datetime import timedelta
        url = self.online.shortcuts().get("school_homework") or HOMEWORK_URL
        text = await self.online.read_page(url, "school")
        if not text or len(text) < 40:
            self.record("homework_read", ok=False, why="no page text")
            return False
        prompt = HOMEWORK_READ.format(today=now.strftime("%A %d %B"), tomorrow=(now + timedelta(days=1)).strftime("%A %d %B"))
        try:
            res = await self.llm.chat([{"role": "system", "content": prompt}, {"role": "user", "content": text}],
                                      tier="fast", max_tokens=600)
        except Exception as e:  # noqa: BLE001
            self.record("homework_read", ok=False, why=str(e)[:120])
            return False
        out = (res.content or "").strip()
        if not out or "NOT_HOMEWORK_PAGE" in out:
            self.record("homework_read", ok=False, why="not the homework page")
            return False
        self.save_homework(out)
        self.record("homework_read", ok=True, chars=len(text))
        return True

    def save_homework(self, result: str) -> None:
        """Today's homework: ready to say when asked, and remembered."""
        self.brain.homework_ready = (time.time(), result)
        self.memory.add(f"Homework from Bromcom, checked {time.strftime('%a %d %b')} at "
                        f"{time.strftime('%H:%M')}: {result}", "plans", source="learned")
        self.record("homework_checked", result=result[:300])

    async def prepare_weather(self) -> None:
        """Works out today's weather report now, so asking for it is instant."""
        try:
            text = await self.weather.report("", "today")
        except Exception as e:  # noqa: BLE001
            log.info("weather not ready: %s", e)
            return
        if text:
            self.weather_ready = (time.time(), text)
            self.brain.weather_ready = self.weather_ready

    def morning_job_done(self, job) -> None:
        if job.status != "done" or getattr(job, "signin_failed", False):
            # Couldn't sign in (or similar): no more background tries today; they'd only fail the same way.
            state = self._morning_state()
            state["blocked_day"] = self.brain.now().date().isoformat()
            self._save_morning(state)
        if job.kind == "school_homework" and job.status == "done" and job.result:
            self.save_homework(job.result)
        elif job.kind == "school_week" and job.status == "done":
            from datetime import date as _date
            from .llm import parse_json_loose
            from .timetable import Timetable
            data = parse_json_loose(job.result or "")
            week = str(data.get("week", "")).upper()[:1] if isinstance(data, dict) else ""
            if week in ("A", "B"):
                # The week the check ran in (it only runs on school days), never a date read off the page:
                # that's how the saved week once went wrong.
                ran = _date.fromtimestamp(job.started)
                Timetable(self.settings.data_dir).set_this_week(week, ran)
                self.record("timetable_week", week=week, checked=ran.isoformat())
        elif job.kind == "school_calendar" and job.status == "done":
            from .llm import parse_json_loose
            from .school_calendar import SchoolCalendar
            data = parse_json_loose(job.result or "")
            off = data.get("off") if isinstance(data, dict) else data
            if isinstance(off, list) and off:
                SchoolCalendar(self.settings.data_dir).save(off)
                self.record("term_dates_updated", days_off=len(off))
            if isinstance(data, dict) and data.get("week_a_mondays"):
                from .timetable import Timetable
                n = Timetable(self.settings.data_dir).set_week_a_mondays(data["week_a_mondays"])
                self.record("week_a_list_updated", weeks=n)

    async def _until_awake(self) -> None:
        while not self.awake:
            await asyncio.sleep(0.5)

    async def online_report(self, job) -> None:
        """A job finished. Don't cut into a conversation: once it's gone quiet, offer the result."""
        if job.quiet:  # Buddy's own early-morning check: kept, not said
            self.morning_job_done(job)
            return
        if job.status == "stopped" or getattr(job, "stopped_by_user", False):
            return  # they stopped it themselves: they know what happened
        if job.status != "done":
            # Said once, in one line, with no "want to hear what happened?" to answer. Not again today for the
            # same kind of job, so retries that fail the same way don't keep bringing it up.
            fkey = (job.kind or job.topic or job.task or "").lower()[:80]
            today = time.strftime("%Y-%m-%d")
            if self.failures_told.get(fkey) == today:
                return
            self.failures_told[fkey] = today
        if job.status == "done" and job.kind == "school_homework" and job.result:
            # Remembered, so Buddy can keep them on top of it later ("what homework have I got?")
            self.memory.add(f"Homework from Bromcom, checked {time.strftime('%a %d %b')}: {job.result}",
                            "plans", source="learned")
        targets = self.devices() or [x for x in self.sessions.values() if x.role == "ui"]
        if not targets:
            return
        s = targets[0]
        await self._until_awake()  # told "off": it keeps the result until they say "hey buddy" again
        for _ in range(2000):  # up to 10 minutes
            quiet_for = time.time() - (self.last_spoke_at or 0)
            if s.state == "idle" and not s.turn_running and not self.conv.pending and quiet_for > 4:
                break
            await asyncio.sleep(0.3)
        key = re.sub(r"\W+", " ", (job.result or "").lower())[:120]
        if key and key in self.reported:
            return  # already told them this (a second job that found the same thing)
        self.reported.append(key)
        self.reported = self.reported[-20:]
        what = job.topic or "that"
        moved_on = self.last_user_at > job.started + 5  # they've talked about other things since asking
        if job.status != "done":
            why = (job.result or "").strip().rstrip(".")
            line = f"I couldn't manage {what}" + (f": {why[:140]}." if why and len(why) < 160 else ".")
            self.conv.add("assistant", line, "(the online job failed; told them once, nothing more to say about it)")
            await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant",
                                     "text": line})
            await s.speak(line)
            return
        if not moved_on and job.result:
            # They asked, and nothing else has come up since: just tell them.
            line = job.result
            self.conv.add("assistant", line, "(the online job I was doing finished; I told them the result)")
            await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant",
                                     "text": line})
            await s.speak(line, then_listen=True)
            return
        line = f"By the way, I've got {what}. Want to hear it?"
        self.conv.pending = {"intent": "online_report", "text": job.result}
        self.conv.add("assistant", line, "(the online job finished; offering the result)")
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant", "text": line})
        await s.speak(line, then_listen=True)

    async def play_user_sound(self, s: Session, name: str) -> None:
        pcm = user_sound(self.settings.data_dir, name)
        if pcm and self.settings["sound_effects"]:
            await s.play_sound(pcm)
            await asyncio.sleep(len(pcm) / BYTES_PER_S)  # let it finish before Buddy speaks

    SENT_CHECKS = (4, 6, 10, 20)  # seconds between looks at how a text got on

    async def _check_sent(self, s: Session, name: str, phone: str, since: float, sid: str = "") -> None:
        """A few seconds after a text: if it failed, say so, and why (Buddy's phone line knows; Dec 2026)."""
        if not sid:
            return
        for wait in self.SENT_CHECKS:
            await asyncio.sleep(wait)
            ok, why = await self.line.result(sid)
            if ok is False:
                await self.announce(s, f"That message to {name} didn't get through: {why}.")
                return
            if ok:
                return

    def _who(self, number: str):
        """The contact with this phone number (matched on its last 9 digits), or None."""
        tail = re.sub(r"\D", "", number or "")[-9:]
        if len(tail) < 7:
            return None
        return next((c for c in self.contacts.list() if re.sub(r"\D", "", c.phone)[-9:] == tail), None)

    async def _inbox_loop(self) -> None:
        """Texts sent to Buddy's own number by people in Contacts: the message sound, then who it's from."""
        while True:
            try:
                await asyncio.sleep(5)
                if not self.line.ready() or not self.contacts.list():
                    continue
                new = []
                for m in await self.line.incoming():
                    c = self._who(m["from"])
                    if c is not None:
                        new.append({"contact": c, "text": m["text"]})
                    else:
                        log.info("text to Buddy's number from someone not in Contacts: ignored")
                targets = self.devices() or list(self.sessions.values())
                for m in new[-3:]:
                    c = m["contact"]
                    log.info("text in from %s", c.name)
                    for s in targets[:1]:
                        if s.state not in ("idle",) or s.ringing:
                            self.brain.add_missed(f"a text from {c.name}")
                            continue
                        await self.play_user_sound(s, "message_received")
                        await self.announce(s, f"You've got a message from {c.name}.", note=(
                            f'(A text from {c.name} just arrived: "{m["text"][:400]}". I only said who '
                            "it's from. If they ask what it says, read it out.)"))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - never let this loop die
                log.exception("inbox loop")

    async def announce(self, s: Session, text: str, note: str = "") -> None:
        """Speak something that isn't a reply to what was just said, and show it in the chat. It goes in the
        conversation too, so "what were you saying?" afterwards gets it again, not "I wasn't saying anything"."""
        if text:
            self.conv.add("assistant", text, note or "(I said this on my own, not as an answer. If they ask what "
                          "I was saying, or missed it, say it again.)")
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant", "text": text})
        await s.speak(text)

    async def respond(self, s: Session, text: str, stt_ms: int = 0, judge: "asyncio.Task | None" = None) -> None:
        if len(text.split()) > 4:  # "okay thanks" isn't moving on to something else
            self.last_user_at = time.time()
        s.turn_running += 1
        timer = timing.current.get()
        if timer:
            timer.text = text
        try:
            await self._respond(s, text, stt_ms, judge)
        finally:
            if judge is not None and not judge.done():
                judge.cancel()
            s.turn_running -= 1
            self.finish_timing(timer)  # if Buddy didn't speak (it's already done if it did)

    def finish_timing(self, timer: "timing.TurnTimer | None") -> None:
        if timer and self.settings["timing_log"]:
            timer.finish(self.settings.data_dir, self.record)

    async def _respond(self, s: Session, text: str, stt_ms: int = 0, judge: "asyncio.Task | None" = None) -> None:
        speaker, s.speaker = s.speaker, {}
        audio, s.turn_audio = s.turn_audio, None
        spelling = (self.conv.pending or {}).get("intent") == "wifi_pass"
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "user",
                                 "text": "(a bit of the Wi-Fi password)" if spelling else text,
                                 **({"speaker": speaker.get("name", "")} if speaker else {})})
        if await self._answer_to_who(s, text, audio):
            return
        if await self._voice_correction(s, text, audio):
            return
        starting = not self.conv.history or time.time() - self.conv.last_active > CONVERSATION_IDLE_S
        hint_kind, hint = self._trouble_hint()
        ctx = {"ringing": s.ringing or next((d.ringing for d in self.devices() if d.ringing), None),
               "say": s.interim, "present": self.present(), "hint": hint,
               # Who's talking: their name, or "unknown voice" when it heard someone it doesn't know yet.
               "speaker": speaker.get("name") or self._same_speaker() or (
                   "unknown voice" if speaker.get("score", 0) > 0 else "")}
        speech, speaking = None, None
        if self._can_stream(s, starting, speaker):
            # Speak Claude's answer while it's being written (speech.py). Still being checked? Get it ready, but
            # don't say it until that's clear.
            speech = SpeechStream(self, timing.current.get(), live=await s.take_live(), allowed=judge)
            name = speaker.get("name", "")
            if (starting and name and self.settings["greet_by_voice"]
                    and time.time() - self.greeted.get(name, 0) > 3600):
                self.greeted[name] = time.time()
                speech.add_text(random.choice([f"Hey {name}!", f"Hi {name}!", f"Alright {name}?"]))
            ctx["on_text"] = speech.feed
            speaking = asyncio.create_task(s.speak_stream(speech))
        work = asyncio.create_task(self.brain.handle(text, self.conv, ctx))
        s.reply_task = work
        try:
            # Only a properly long wait gets a "one sec" (see STILL_WORKING_AFTER_S).
            done, _ = await asyncio.wait({work}, timeout=STILL_WORKING_AFTER_S)
            if not done and not ctx.get("said_while") and not (speech and speech.started):
                ctx["said_while"] = True
                await s.interim(heard_you(text))
            reply: Reply = await asyncio.wait_for(work, timeout=MAX_REQUEST_SECONDS)
        except asyncio.TimeoutError:
            log.warning("a request ran over an hour and was stopped: %s", text[:80])
            reply = Reply("Sorry, that was taking over an hour, so I stopped it completely.", intent="error")
            self.record("error", where="brain", error="over an hour: stopped")
        except Exception as e:  # noqa: BLE001
            log.exception("brain failed")
            reply = Reply("Ah, sorry, something went a bit wrong on my end. Give it another go?", intent="error")
            self.record("error", where="brain", error=str(e))
        if speech is not None and reply.streamed:
            speech.all_written()
        if judge is not None:
            try:
                verdict = await asyncio.wait_for(judge, timeout=4.0)
            except Exception:  # noqa: BLE001 - can't tell: answer, as before
                verdict = None
            if verdict is False:
                if speaking is not None:
                    speaking.cancel()
                    s.stop_stream(speech)
                self._undo_turn(text, reply)
                said = intents.strip_wake(text).strip() or text
                again = any(time.time() - t < ASK_IF_FOR_ME_WITHIN_S for t, _ in self.brain.overheard)
                self.brain.overhear(said)
                if again and time.time() - self.asked_for_me_at > 180:
                    # Twice running it decided "not for me": it may be wrong, so ask (Dec 2026: "Hey buddy, you're
                    # gonna call me in a minute, okay?" was ignored three times over). Yes = answer what they said.
                    self.asked_for_me_at = time.time()
                    self.conv.pending = {"intent": "for_me", "text": said}
                    self.record("heard", session=s.id, heard=text, for_buddy=None, how="asked if it was for me",
                                stt_ms=stt_ms)
                    ask = random.choice(["Sorry, are you talking to me?", "Oh, are you talking to me?"])
                    await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id,
                                             "role": "assistant", "text": ask, "intent": "for_me"})
                    await s.speak(ask, then_listen=True)
                    return
                self.record("heard", session=s.id, heard=text, for_buddy=False, how="checked alongside the answer",
                            stt_ms=stt_ms)
                await self.note(s, f'Heard "{text}" and decided it wasn\'t for me.')
                await s.set_state("idle")
                return
        if ctx.get("hint_used"):
            self.offered[hint_kind] = time.time()
            self.record("offered_help", kind=hint_kind)
        if reply.intent == "repeat":
            self.trouble.append((time.time(), "repeat"))
            if self._troubles("repeat", 300) >= 2 and time.time() - self.offered.get("hearing_buddy", 0) > 3 * 3600:
                # They keep asking what Buddy said: offer (once) to speak up or slow down.
                self.offered["hearing_buddy"] = time.time()
                reply.text = reply.text.rstrip() + " By the way, want me to speak up a bit, or talk a bit slower?"
                reply.follow_up = True
                self.record("offered_help", kind="hearing_buddy")
        if speech is not None:
            if s.paused is not None and not speech.played:
                # An alarm broke in before any of the answer was heard: hold it, as before streaming.
                speaking.cancel()
                try:
                    await speaking
                except asyncio.CancelledError:
                    pass
                ctx.pop("check_later", None)
                if reply.streamed and self.settings["fact_check"] and reply.intent in ("llm", "llm_deep"):
                    reply = await self.brain.check_after(text, self.conv, ctx, reply.text) or reply
            else:
                await self._finish_streamed(s, text, reply, speech, speaking, ctx, stt_ms)
                return
        s.turns += 1
        s.last_intent = reply.intent or ""
        if s.ringing and s.paused is not None and reply.intent not in ("stop", "off", "snooze"):
            # An alarm went off while this was being worked out: keep it for when the alarm stops.
            for act in reply.actions:
                await self.apply_action(s, act)
            s.paused = {"what": "held", "text": reply.text, "follow_up": reply.follow_up}
            await s.set_state("idle")
            self.record("turn", session=s.id, heard=text, said=reply.text, intent=reply.intent, model=reply.model,
                        stt_ms=stt_ms, brain_ms=reply.ms, held_for_alarm=True)
            return
        if (s.paused is not None and s.paused["what"] == "thinking" and reply.text
                and reply.intent not in ("stop", "off", "snooze")):
            # An alarm came and went while this was being worked out: say sorry, then answer.
            s.paused = None
            reply.text = random.choice(SORRY) + " " + reply.text
        for act in reply.actions:
            await self.apply_action(s, act)
        if starting and reply.text and reply.intent not in QUIET_INTENTS and self.settings["greet_by_voice"]:
            self._greet(reply, speaker, audio)
        secret = reply.intent == "wifi_pass"  # Wi-Fi password spelling: not shown or logged
        self.record("turn", session=s.id, heard="(hidden)" if secret else text,
                    said="(hidden)" if secret else reply.text, intent=reply.intent, model=reply.model,
                    stt_ms=stt_ms, brain_ms=reply.ms)
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant",
                                 "text": "(talking about the Wi-Fi password)" if secret else reply.text,
                                 "model": reply.model, "intent": reply.intent})
        if reply.text:
            await s.speak(reply.text, then_listen=reply.follow_up)
        else:
            if reply.intent in ("off", "stop"):
                await self.note(s, f'Went quiet: I took "{text}" as {"off" if reply.intent == "off" else "stop"}.')
            elif reply.intent not in ("music",):
                await self.note(s, f'Heard "{text}" but had nothing to say back.')
            await s.set_state("idle")

    # ---------- Wi-Fi by voice (the desk unit scans and joins; brain.py does the talking) ----------
    async def wifi_scan(self) -> list[dict] | None:
        """Ask the desk unit which networks it can see. None if it doesn't answer."""
        devs = self.devices()
        if not devs:
            return None
        self._wifi_wait = asyncio.get_running_loop().create_future()
        await devs[0].send_json({"type": "wifi_scan"})
        try:
            msg = await asyncio.wait_for(self._wifi_wait, timeout=12)
        except asyncio.TimeoutError:
            return None
        self.last_scan = [n for n in msg.get("networks", []) if n.get("ssid")]
        self.wifi_current = msg.get("current", "")
        return self.last_scan

    async def sd_test(self) -> dict:
        """Ask the desk unit to test its SD card reader step by step."""
        devs = self.devices()
        if not devs:
            return {"ok": False, "steps": [], "hint": "Buddy isn't connected, so it can't test the card. Plug it in first."}
        self._sd_wait = asyncio.get_running_loop().create_future()
        await devs[0].send_json({"type": "sd_test"})
        try:
            msg = await asyncio.wait_for(self._sd_wait, timeout=45)
        except asyncio.TimeoutError:
            ver = str(devs[0].info.get("fw", "") or "")
            if ver and tuple(int(x) for x in re.findall(r"\d+", ver)[:3]) < (1, 7, 4):
                return {"ok": False, "steps": [], "hint": f"The board has firmware {ver}, which can't run this test. "
                        "Plug the board into the Mac by USB and double-click \"Put Buddy on the board\" on the Desktop."}
            return {"ok": False, "steps": [], "hint": "The board started the test but didn't send the answer back in time "
                    "(it can get stuck when a card half-answers). Press Show board log below and send Claude what it says."}
        result = {"ok": bool(msg.get("ok")), "steps": list(msg.get("steps", [])), "hint": str(msg.get("hint", ""))}
        self.record("sd_test", **result)
        return result

    def sd_test_arrived(self, msg: dict) -> None:
        if self._sd_wait is not None and not self._sd_wait.done():
            self._sd_wait.set_result(msg)

    def wifi_list_arrived(self, msg: dict) -> None:
        if self._wifi_wait is not None and not self._wifi_wait.done():
            self._wifi_wait.set_result(msg)

    async def wifi_join(self, ssid: str, password: str) -> None:
        """Tell the desk unit to join a network. It goes back to the old one if this doesn't work."""
        devs = self.devices()
        if not devs:
            return
        self.record("wifi_change", to=ssid, password_given=bool(password))  # never the password itself
        await asyncio.sleep(4.0)  # let it finish saying "joining now" first
        await devs[0].send_json({"type": "wifi_join", "ssid": ssid, "pass": password})

    async def wifi_join_result(self, s: Session, hello: dict) -> None:
        """The desk unit is back after a Wi-Fi change: say how it went."""
        await asyncio.sleep(1.5)
        ssid, now = hello.get("wifi_join_ssid", ""), hello.get("ssid", "")
        if hello.get("wifi_join") == "ok":
            text = f"I'm on {ssid} now."
        else:
            text = (f"I couldn't join {ssid}. The password might not be quite right, or it's out of range, "
                    f"so I've gone back to {now or 'the Wi-Fi I was on'}. Want to try again?")
        self.record("wifi_changed", result=hello.get("wifi_join"), ssid=ssid, now=now)
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant", "text": text})
        await s.speak(text, then_listen=text.endswith("?"))

    def _troubles(self, kind: str, within_s: float) -> int:
        cutoff = time.time() - within_s
        return sum(1 for t, k in self.trouble if k == kind and t >= cutoff)

    def _trouble_hint(self) -> tuple[str, str]:
        """Something worth offering help with, at most once every 3 hours each: ("kind", "what to offer")."""
        n = self._troubles("not_heard", 900)
        if n >= 2 and time.time() - self.offered.get("hearing_them", 0) > 3 * 3600:
            return "hearing_them", (f"in the last few minutes you listened {n} times and heard nothing, or couldn't "
                                    "make out the words. Offer to listen more carefully: pick up quieter voices "
                                    "(listen_sensitivity lower), turn the mic up (device_mic_shift lower), or wait a "
                                    "little longer before deciding they've finished (end_of_speech_ms higher).")
        return "", ""

    def insight(self) -> str:
        """How Buddy is doing, in a few lines (for get_settings): speed, connection, voice, hearing."""
        from .timing import LABELS, STAGES, recent
        lines = []
        turns = recent(self.settings.data_dir / "timings.jsonl", 10)
        if turns:
            avg = sum(t["total"] for t in turns) / len(turns)
            stages = {k: [t[k] for t in turns if t.get(k)] for k in STAGES if k != "total"}
            slow = max(stages, key=lambda k: sum(stages[k]) / len(turns) if stages[k] else 0)
            lines.append(f"Answer speed (end of their speech to your first word): last {turns[0]['total'] / 1000:.1f} s, "
                         f"average of the last {len(turns)} {avg / 1000:.1f} s (goal 0.8 s). The slowest part is "
                         f"'{LABELS[slow]}' (about {sum(stages[slow]) / len(turns) / 1000:.1f} s).")
        else:
            lines.append("Answer speed: no timed answers yet.")
        devs = self.devices()
        lines.append("Desk unit: " + (", ".join(f"{d.name} connected (Wi-Fi signal {d.info.get('rssi', '?')} dBm)"
                                                for d in devs) if devs else "not connected"))
        q = getattr(self.tts.eleven, "quota", None) if hasattr(self.tts, "eleven") else None
        if q and q.get("limit"):
            lines.append(f"Voice (ElevenLabs): {q.get('used')} of {q.get('limit')} characters used this month.")
        lines.append(f"Last voice used: {getattr(self.tts, 'last_engine', '') or 'none yet'}. "
                     f"Ears: {self.stt.status().get('engine', '?')}.")
        people = self.voiceid.status(float(self.settings["voice_trust_seconds"]))["people"]
        if people:
            lines.append("Voices you know: " + ", ".join(p["name"] + ("" if p["trusted"] else " (still learning)")
                                                        for p in people) + ".")
        lines.append(f"Trouble lately: heard nothing or no words {self._troubles('not_heard', 3600)} times, "
                     f"asked to repeat {self._troubles('repeat', 3600)} times in the last hour.")
        return "\n".join(lines)

    def _can_stream(self, s: Session, starting: bool, speaker: dict) -> bool:
        """Stream this answer? Not when it has to be held back: a new voice is asked "who's this?" first,
        an alarm is going, or a missed alarm has to be worked into the answer."""
        if (not self.settings["stream_replies"] or self.settings.get("speak_mode", "whole") == "whole"
                or s.ringing or s.paused is not None or self.brain.missed):
            return False
        unknown = (speaker and not speaker.get("name") and not speaker.get("learning")
                   and speaker.get("score", 0) > 0)
        return not (starting and unknown and self.settings["greet_by_voice"])

    async def _finish_streamed(self, s: Session, text: str, reply: Reply, speech, speaking, ctx: dict,
                               stt_ms: int) -> None:
        """The brain is done and the answer may already be half spoken: add anything that wasn't
        streamed, let the speaking finish, then check facts (and correct, if needed)."""
        s.turns += 1
        s.last_intent = reply.intent or ""
        for act in reply.actions:
            await self.apply_action(s, act)
        if reply.text and not reply.streamed:
            speech.add_text(reply.text)  # a quick command, or a confirmation: said in one go
        check = None
        if ctx.get("check_later") and reply.text:
            check = asyncio.create_task(self.brain.check_after(text, self.conv, ctx, reply.text))
        # Keep listening afterwards only if it asked something and nothing needs correcting.
        follow = reply.follow_up
        speech.then_listen = follow and check is None
        speech.end()
        said = speech.text or reply.text
        secret = reply.intent == "wifi_pass"  # Wi-Fi password spelling: not shown or logged
        self.record("turn", session=s.id, heard="(hidden)" if secret else text, said="(hidden)" if secret else said,
                    intent=reply.intent, model=reply.model, stt_ms=stt_ms, brain_ms=reply.ms, streamed=reply.streamed)
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant",
                                 "text": "(talking about the Wi-Fi password)" if secret else said,
                                 "model": reply.model, "intent": reply.intent})
        await speaking
        if not speech.n_sentences:
            if reply.intent in ("off", "stop"):
                await self.note(s, f'Went quiet: I took "{text}" as {"off" if reply.intent == "off" else "stop"}.')
            elif reply.intent not in ("music",):
                await self.note(s, f'Heard "{text}" but had nothing to say back.')
            await s.set_state("idle")
        if check is not None:
            try:
                fix = await check
            except Exception:  # noqa: BLE001 - a failed check mustn't break anything
                log.exception("fact-check after speaking failed")
                fix = None
            if fix:
                self.record("corrected", heard=text, said=fix.text)
                await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id,
                                         "role": "assistant", "text": fix.text, "intent": "correction"})
                await s.speak(fix.text, then_listen=False)
            elif follow and s.hands_free and s.state == "idle":
                await s.start_listening(earcon=False, no_speech_s=5.0)
                s.follow_up = "after"

    def _greet(self, reply: Reply, speaker: dict, audio: np.ndarray | None) -> None:
        """Start of a conversation. Someone it knows: "Hey Wells!" (at most once an hour each). A voice it
        doesn't know: hold the answer and ask "Oh, hello! Who's this?" first."""
        name = speaker.get("name", "")
        if speaker.get("learning"):
            return  # already asked who they are; still learning their voice
        if name:
            if time.time() - self.greeted.get(name, 0) > 3600:
                self.greeted[name] = time.time()
                reply.text = random.choice([f"Hey {name}!", f"Hi {name}!", f"Alright {name}?"]) + " " + reply.text
            return
        # Only ask when it really heard a voice (score > 0) and it wasn't close to anyone saved.
        if speaker and speaker.get("score", 0) > 0 and audio is not None:
            self.asked_who = {"text": reply.text, "follow_up": reply.follow_up, "audio": audio, "at": time.time(),
                              "best": speaker.get("best", ""), "score": speaker.get("score", 0)}
            reply.text, reply.follow_up = "Oh, hello! Who's this?", True
            self.record("asked_who", score=speaker.get("score"), closest=speaker.get("best"))

    async def _answer_to_who(self, s: Session, text: str, audio: np.ndarray | None) -> bool:
        """The reply to "who's this?": remember their voice under that name, then give the answer they were
        waiting for. Returns False if it wasn't a name (then it's treated as a new request)."""
        pend, self.confirm_who = self.confirm_who, None
        if pend and time.time() - pend["at"] < 90:
            # "Did I get that right, Sam?"
            again = intents.name_answer(text)
            if YES_NAME.search(text) and not NO_NAME.search(text):
                return await self._save_who(s, pend["asked"], pend["name"], [pend["audio"], audio], known=False)
            if again and again.lower() != pend["name"].lower():
                return await self._save_who(s, pend["asked"], again, [pend["audio"], audio], known=False)
            if NO_NAME.search(text):
                self.asked_who = {**pend["asked"], "at": time.time()}
                await s.speak("Sorry! What's your name?", then_listen=True)
                return True
            return False
        asked, self.asked_who = self.asked_who, None
        if not asked or time.time() - asked["at"] > 90:
            return False
        name = intents.name_answer(text)
        by_sound, sounded = "", 0.0
        if audio is not None and len(text.split()) <= 5:
            try:  # their own name, said the way they said it in voice setup ("Wales" heard, "Wells" meant)
                by_sound, sounded = await asyncio.to_thread(self.voiceid.name_match, audio)
            except Exception:  # noqa: BLE001
                by_sound = ""
            self.record("name_by_sound", heard=name or text, closest=by_sound, score=sounded)
            if by_sound and sounded >= NAME_MATCH:
                name = by_sound
        if not name:
            return False
        known = name.lower() in {n.lower() for n in self.voiceid.people}
        if known:
            name = next(n for n in self.voiceid.people if n.lower() == name.lower())
        else:
            # A new name: check it before saving anyone under it (a mis-heard sentence once became "Say About").
            self.confirm_who = {"asked": asked, "name": name, "audio": audio, "at": time.time()}
            await s.speak(f"Nice to meet you! Did I get that right, {name}?", then_listen=True)
            return True
        return await self._save_who(s, asked, name, [audio], known=True)

    async def _save_who(self, s: Session, asked: dict, name: str, extra: list, known: bool) -> bool:
        """Remember their voice under that name, then give the answer they were waiting for."""
        learnt = 0.0
        for pcm in [asked["audio"], *extra]:
            if pcm is None:
                continue
            try:
                r = await asyncio.to_thread(self.voiceid.add_audio, name, pcm, "talking to Buddy")
                learnt += r["seconds"]
            except VoiceIDError:
                pass  # too short to learn from
        self.record("voice_learnt", name=name, seconds=round(learnt, 1), already_known=known)
        self.greeted[name] = time.time()
        hello = (f"Oh, sorry {name}, I didn't recognise you!" if known else f"Lovely, hi {name}!")
        if not learnt and not known:
            hello += " I'll learn your voice as we chat."
        said = " ".join(x for x in (hello, asked["text"]) if x)
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant", "text": said})
        await s.speak(said, then_listen=asked["follow_up"])
        return True

    async def _voice_correction(self, s: Session, text: str, audio: np.ndarray | None) -> bool:
        """'No, I'm Wells' after Buddy took them for someone else: move what it just learnt to the right person,
        learn from this sentence too, and say sorry."""
        name = intents.correction_name(text)
        last = self.last_who
        if not name or not last or time.time() - last.get("at", 0) > 120 or self.voiceid is None:
            return False
        wrong = last.get("name", "")
        if not wrong or wrong.lower() == name.lower():
            return False
        name = next((n for n in self.voiceid.people if n.lower() == name.lower()), name)
        learnt = self.last_learnt
        if learnt.get("name") == wrong and learnt.get("at", 0) >= last.get("at", 0) - 1:
            await asyncio.to_thread(self.voiceid.remove_last, wrong, float(learnt.get("seconds", 0)))
            self.last_learnt = {}
        if last.get("print") is not None:
            await asyncio.to_thread(self.voiceid.add_print, name, last["print"], float(last.get("seconds", 0)),
                                    "corrected by you", True)
        if audio is not None:
            try:
                await asyncio.to_thread(self.voiceid.add_audio, name, audio, "corrected by you")
            except VoiceIDError:
                pass
        self.last_sure = (name, time.time())
        self.greeted[name] = time.time()
        self.last_who = {**last, "name": name}
        self.record("voice_corrected", wrong=wrong, right=name)
        line = f"Sorry {name}, my mistake! I'll remember that's your voice."
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant", "text": line})
        await s.speak(line)
        return True

    async def apply_action(self, s: Session, act: dict) -> None:
        kind = act.get("type")
        if kind == "sleep":
            self.set_awake(False)
        elif kind == "volume":
            await self.broadcast({"type": "volume", "level": act["level"]})
        elif kind == "sound":  # e.g. the "message sent" sound, played before Buddy says so
            await self.play_user_sound(s, act.get("name", ""))
        elif kind == "call":  # ring them through Buddy's phone line; it says how it went
            self._soon(self.calls.start(s, act.get("name", ""), act.get("phone", "")))
        elif kind == "sent_text":  # ask Buddy's phone line in a moment whether it arrived
            self._soon(self._check_sent(s, act.get("name", ""), act.get("phone", ""), time.time(),
                                        act.get("sid", "")))
        elif kind == "stop":
            if s.state == "speaking":
                await s.stop_speaking()
        elif kind == "alarm_stop":
            targets = [x for x in self.sessions.values() if x.ringing] or self.devices()
            for x in targets:
                await x.send_json({"type": "alarm_stop", "quiet": act.get("quiet", False)})
                x.ringing = None

    # ---------- alarms ----------
    def _resolve(self, alarm_id: str | None) -> Alarm | None:
        if not alarm_id:
            return None
        return self.alarms.get(alarm_id) or self.fired_cache.get(alarm_id)

    async def alarm_fired(self, s: Session, alarm_id: str | None, kind: str | None) -> None:
        a = self._resolve(alarm_id)
        if a:
            self.fired_cache[a.id] = a
            self.alarms.fired(a.id)
        kind = (a.kind if a else kind) or "alarm"
        self.record("alarm_fired", session=s.id, id=alarm_id, kind=kind, label=a.label if a else "")
        if kind == "reminder":
            busy = await self.pause_for_alarm(s)
            await asyncio.sleep(1.6)  # let the chime finish first
            text = f"Here's your reminder: {a.label}." if a and a.label else "This is your reminder."
            await self.announce(s, text)
            self._soon(self._watch_heard(f'a reminder to {a.label}' if a and a.label else "a reminder"))
            if busy:
                self._soon(self._resume_after_alarm(s, s.turns))
        else:
            await self.pause_for_alarm(s)
            s.reset_ring_ears()
            s.ringing = alarm_id
            await self.broadcast_ui({"type": "event", "kind": "ringing", "session": s.id, "id": alarm_id,
                                     "label": a.label if a else "", "alarm_kind": kind})
            number = (a.sound or int(self.settings["default_alarm_sound"])) if a and kind == "alarm" else 0
            if number:
                self._soon(self._ring_with_sound(s, alarm_id, number))
            if kind == "alarm":
                self.ring_started[alarm_id] = datetime.now(ZoneInfo(self.settings["timezone"]))
                self._soon(self._give_up_after(s, alarm_id, 30))

    async def _give_up_after(self, s: Session, alarm_id: str | None, seconds: float) -> None:
        """Nobody answered the alarm: stop it (older board software rings for 10 minutes)."""
        await asyncio.sleep(seconds)
        if s.ringing == alarm_id:
            self.timed_out.add(alarm_id)
            await s.send_json({"type": "alarm_stop", "reason": "timeout"})

    async def _ring_with_sound(self, s: Session, alarm_id: str | None, number: int) -> None:
        """Play your alarm sound on a loop while the alarm rings. The board stops its own beeps while
        this sound arrives, and goes back to them if it stops (the laptop went to sleep, say)."""
        pcm = await asyncio.to_thread(self.sounds.pcm, number)
        if not pcm:
            return
        started = time.monotonic()
        while s.ringing == alarm_id and time.monotonic() - started < 40:
            s.seq = (s.seq + 1) % 256
            seq = s.seq
            await s.send_json({"type": "audio_start", "seq": seq, "rate": SR, "text": "", "ring": True})
            t0, sent = time.monotonic(), 0
            for i in range(0, len(pcm), 3200):
                if s.ringing != alarm_id:
                    break
                ahead = sent / BYTES_PER_S - (time.monotonic() - t0)
                if ahead > 0.6:
                    await asyncio.sleep(ahead - 0.6)
                await s.send_audio(seq, pcm[i:i + 3200])
                sent += 3200
            await s.send_json({"type": "audio_end", "seq": seq, "bytes": sent})
            await asyncio.sleep(max(0.0, sent / BYTES_PER_S - (time.monotonic() - t0)) + 0.4)
        if s.ringing != alarm_id:
            await s.send_json({"type": "stop_audio", "seq": s.seq})

    async def pause_for_alarm(self, s: Session) -> bool:
        """An alarm is going off: stop talking (or listening) and remember where the conversation was,
        to carry on once it's stopped. Returns True if there was a conversation to pause."""
        if s.paused is not None:
            return True
        if s.state == "speaking" and s.speaking_text and not (s.interim_task and not s.interim_task.done()):
            await s.stop_speaking()  # notes how far it got in conv.interrupted
            s.paused = {"what": "speaking", "text": self.conv.interrupted}
            self.conv.interrupted = ""
        elif s.state == "listening" and not s.silent:
            s.capture, s.ptt = [], False
            await s.set_state("idle")
            s.paused = {"what": "listening"}
        elif s.turn_running or s.state == "thinking":
            if s.interim_task and not s.interim_task.done():
                s.interim_task.cancel()
                await s.send_json({"type": "stop_audio", "seq": s.seq})
                s.seq = (s.seq + 1) % 256
            s.paused = {"what": "thinking"}
        else:
            return False
        self.record("paused_for_alarm", session=s.id, what=s.paused["what"])
        return True

    async def _resume_after_alarm(self, s: Session, turns_then: int, prefix: str = "") -> None:
        """The alarm has stopped: pick the conversation back up, unless they've moved on."""
        for _ in range(150):  # let a "stop"/"snooze" exchange finish first (up to 30 s)
            if s.ringing:
                return  # another alarm: it will resume after that one
            if s.state not in ("listening", "thinking", "speaking") and not s.turn_running:
                break
            await asyncio.sleep(0.2)
        p, s.paused = s.paused, None
        if not p:
            return
        moved_on = s.turns > turns_then and s.last_intent not in ("stop", "snooze", "thanks", "")
        if moved_on or s.last_intent == "off":
            if p["what"] in ("speaking", "held") and p.get("text"):
                self.conv.interrupted = p["text"]  # still there for "carry on"
            return
        sorry = random.choice(SORRY)
        follow_up = False
        if p["what"] == "speaking" and p.get("text"):
            text = random.choice(AS_I_WAS_SAYING) + " " + p["text"]
        elif p["what"] == "held" and p.get("text"):
            text, follow_up = sorry + " " + p["text"], bool(p.get("follow_up"))
        elif p["what"] == "listening":
            text, follow_up = random.choice(YOU_WERE_SAYING), True
        else:
            text = ""
        text = " ".join(x for x in (prefix, text) if x)
        if not text:
            return
        self.record("resumed_after_alarm", session=s.id, what=p["what"])
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant", "text": text})
        await s.speak(text, then_listen=follow_up)

    async def ring_heard(self, s: Session, audio: np.ndarray) -> None:
        """Something said while the alarm rang (no "hey buddy" needed): act on "stop" or "snooze"."""
        try:
            text = await self.stt.transcribe(audio, "", len(audio) / SR)
        except STTError:
            return
        finally:
            s.ring_busy = False
        cmd = intents.ring_command(text)
        if text.strip():
            self.record("heard_while_ringing", session=s.id, heard=text, command=cmd[0] if cmd else None)
        if not cmd or not s.ringing:
            return
        alarm_id = s.ringing
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "user", "text": text})
        if cmd[0] == "stop":
            await self.apply_action(s, {"type": "alarm_stop"})
            return
        minutes = cmd[1] or int(self.settings["snooze_minutes"])
        a = self._resolve(alarm_id)
        if a:
            self.alarms.snooze(a, minutes)
        line = f"Okay, snoozing for {minutes} minutes."
        if s.paused is not None:
            s.paused["prefix"] = line  # said together with picking the conversation back up
            await self.apply_action(s, {"type": "alarm_stop", "quiet": True})
        else:
            await self.apply_action(s, {"type": "alarm_stop", "quiet": True})
            await self.announce(s, line)

    async def alarm_stopped(self, s: Session, alarm_id: str | None, reason: str) -> None:
        a = self._resolve(alarm_id)
        s.ringing = None
        s.reset_ring_ears()
        if s.paused is not None:
            # It broke into a conversation: no briefing, just carry on where we were.
            rang_at = self.ring_started.pop(alarm_id, None)
            self.timed_out.discard(alarm_id)
            self.record("alarm_stopped", session=s.id, id=alarm_id, reason=reason)
            await self.broadcast_ui({"type": "event", "kind": "ringing", "session": s.id, "id": None})
            self._soon(self._resume_after_alarm(s, s.turns, s.paused.pop("prefix", "")))
            return
        rang_at = self.ring_started.pop(alarm_id, None)
        if a and a.kind == "alarm" and (reason == "timeout" or alarm_id in self.timed_out):
            self.timed_out.discard(alarm_id)
            when = rang_at or datetime.now(ZoneInfo(self.settings["timezone"]))
            self.brain.add_missed(f"your {spoken_time(when)} alarm" + (f" ({a.label})" if a.label else ""))
            self.record("alarm_missed", session=s.id, id=alarm_id, at=spoken_time(when))
            await self.broadcast_ui({"type": "event", "kind": "ringing", "session": s.id, "id": None})
            return  # no briefing: nobody's there to hear it
        self.record("alarm_stopped", session=s.id, id=alarm_id, reason=reason)
        await self.broadcast_ui({"type": "event", "kind": "ringing", "session": s.id, "id": None})
        if not a or a.kind != "alarm" or reason == "snooze":
            return
        now = datetime.now(ZoneInfo(self.settings["timezone"]))
        if self.settings["morning_briefing"] and 4 <= now.hour < 12:
            await self.announce(s, await self.morning_briefing(a, now))
        elif a.label:
            await self.announce(s, f"That was your {a.label} alarm.")

    async def morning_briefing(self, a: Alarm, now: datetime) -> str:
        name = self.settings["user_name"]
        parts = [f"Good morning{', ' + name if name else ''}. It's {spoken_time(now)} on {DAY_NAMES[now.weekday()]}."]
        if a.label:
            parts.append(f"That was your {a.label} alarm.")
        parts.append(await self.weather.spoken("today"))
        end_of_day = now.replace(hour=23, minute=59).timestamp()
        todays = [x for ts, x in self.alarms.upcoming(time.time(), horizon_s=end_of_day - time.time())
                  if x.kind == "reminder"]
        if todays:
            r = todays[0]
            parts.append(f"You've got a reminder later to {r.label}.")
        return " ".join(parts)

    async def _scheduler(self) -> None:
        """Rings alarms in web pages, and keeps bookkeeping right when no device is online."""
        while True:
            try:
                await asyncio.sleep(1.0)
                now = time.time()
                for ts, a in self.alarms.upcoming(now - 2.0, horizon_s=3.0):
                    key = (a.id, int(ts))
                    if ts > now or key in self.ui_fired:
                        continue
                    self.ui_fired.add(key)
                    self.fired_cache[a.id] = a
                    if a.kind == "check":  # a smart reminder: done on the Mac, said only if there's something
                        self.alarms.fired(a.id, now)
                        self._soon(self.run_check(a))
                        continue
                    for ui in [x for x in self.sessions.values() if x.role == "ui"]:
                        await ui.send_json({"type": "alarm_fire", "id": a.id, "kind": a.kind, "label": a.label})
                        if a.kind == "reminder":
                            self._soon(self._ui_reminder(ui, a))
                        else:
                            ui.ringing = a.id
                    if not self.devices():
                        self.alarms.fired(a.id, now)
                if len(self.ui_fired) > 500:
                    self.ui_fired = {k for k in self.ui_fired if k[1] > now - 3600}
                if len(self.fired_cache) > 100:
                    self.fired_cache = dict(list(self.fired_cache.items())[-50:])
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("scheduler tick failed")

    async def _ui_reminder(self, ui: Session, a: Alarm) -> None:
        await asyncio.sleep(1.6)
        await self.announce(ui, f"Here's your reminder: {a.label}." if a.label else "This is your reminder.")
        if not self.devices():  # (with a desk unit, alarm_fired watches for this one)
            self._soon(self._watch_heard(f"a reminder to {a.label}" if a.label else "a reminder"))

    HEARD_WITHIN_S = 180  # nobody talks to Buddy this long after a reminder: they probably weren't there

    async def _watch_heard(self, what: str, said_at: float | None = None) -> None:
        """After a reminder is said: if nobody talks to Buddy for a few minutes, they probably weren't there.
        Then the desk unit shows the missed light, and Buddy mentions it the next time they talk."""
        said_at = said_at or time.time()
        await asyncio.sleep(self.HEARD_WITHIN_S)
        if self.last_user_at < said_at:
            self.brain.add_missed(what)
            self.record("reminder_missed", what=what[:200])

    async def run_check(self, a: Alarm) -> str:
        """A smart reminder's time: Buddy does the check, and only speaks if there's something to tell."""
        try:
            text = await asyncio.wait_for(self.brain.run_check(a.task or a.label, a.label), timeout=180)
        except Exception as e:  # noqa: BLE001
            log.warning("check %s failed: %s", a.id, e)
            self.record("check_ran", id=a.id, label=a.label, ok=False, why=str(e)[:160])
            return ""
        self.record("check_ran", id=a.id, label=a.label, ok=True, said=text[:300])
        if not text:
            return ""  # nothing to tell them: stays quiet
        targets = self.devices() or [x for x in self.sessions.values() if x.role == "ui"]
        what = f"this, from your {a.label} check: {text}" if a.label else f"this: {text}"
        if not targets:
            self.brain.add_missed(what)  # nobody's connected: said next time, with the light on
            return text
        s = targets[0]
        busy = await self.pause_for_alarm(s)
        await s.earcon("chime")
        await asyncio.sleep(1.0)
        await self.announce(s, text, f"(my scheduled check: {a.label}; I said this on my own. If they ask what I "
                               "was saying, or missed it, say it again.)")
        self._soon(self._watch_heard(what))
        if busy:
            self._soon(self._resume_after_alarm(s, s.turns))
        return text

    async def _refresh_homework(self) -> bool:
        """Read Bromcom's homework page now (for a scheduled check that needs today's homework)."""
        return await self.read_homework(datetime.now(ZoneInfo(self.settings["timezone"])))

    async def _housekeeping(self) -> None:
        last_push = time.time()
        last_daily = ""
        while True:
            try:
                await asyncio.sleep(15)
                now = time.time()
                idle = now - self.conv.last_active
                if self.conv.transcript and idle > 60:
                    transcript, self.conv.transcript = self.conv.transcript, []
                    result = await self.memory_mgr.learn_from(transcript)
                    self.record("memory_learning", result=result, status=self.memory_mgr.last_status)
                if self.conv.pending and idle > 600:
                    self.conv.pending = None  # a question Buddy asked long ago isn't waiting any more
                if (self.conv.history or self.conv.summary) and idle > CONVERSATION_IDLE_S:
                    await self.brain.end_conversation(self.conv)  # summarised for later today, then a fresh start
                if now - last_push > 3600:
                    last_push = now
                    await self.push_schedule()
                    await self.tts.eleven.refresh_quota()
                local = datetime.now(ZoneInfo(self.settings["timezone"]))
                day = local.strftime("%Y-%m-%d")
                if local.hour == 4 and last_daily != day:
                    last_daily = day
                    self.alarms.cleanup()
                    if self.memory_mgr.needs_compaction():
                        r = await self.memory_mgr.compact()
                        self.record("memory_compaction", result=r)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("housekeeping failed")

    def llm_status(self) -> dict:
        """Claude (the brain), in the shape the web page expects."""
        claude = self.llm.status()
        return {
            "brain": "claude", "claude": claude,
            "fast": [claude["fast"]], "smart": [claude["smart"]],
            "last_error": claude["last_error"],
        }

    def status(self) -> dict:
        return {
            "sessions": [{"id": s.id, "role": s.role, "name": s.name, "state": s.state, "hands_free": s.hands_free,
                          "since": s.connected_at, "info": s.info, "ringing": s.ringing}
                         for s in self.sessions.values()],
            "keys": self.settings.secret_status(),
            "llm": self.llm_status(),
            "stt": self.stt.status(),
            "listening": {"awake": self.awake, "room": self.room_listening_active()},
            "tts": self.tts.status(),
            "memory": {"count": len(self.memory), "status": self.memory_mgr.last_status},
            "weather_error": self.weather.last_error,
            "music": self.music.status(),
            "alarm_sounds": self.sounds.status(),
            "voiceid": self.voiceid.status(float(self.settings["voice_trust_seconds"])),
        }
