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
import copy
import collections
import json
import logging
import random
import re
import time
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from fastapi import WebSocket

from . import closers, board_limits, night, scorecard, forbuddy, health, intents, launch, misheard, moments, spend, timing, selfcheck, tts, turns, version, vocab, wakeguard
from .alarms import Alarm, AlarmStore, DAY_NAMES, spoken_time
from .reminders import ASKED, Reminders, missed_words
from .audio import rms_dbfs
from .brain import CONVERSATION_IDLE_S, Brain, Conversation, Reply
from .claude import ClaudeLLM
from .config import MAX_REQUEST_SECONDS, Settings
from .echo import EchoReference
from .echo_live import LiveCleaner
from .ainews import AiNews
from .groq import GroqLLM
from .launch import Launch
from .mailwatch import Inbox, spoken_new
from .contacts import ContactBook
from .listening import ContextJudge, ends_asking, finished, looks_like_answer, plainly_a_request, trails_off
from .messaging import Messenger
from .calls import Calls
from .twilio_line import TwilioLine
from .memory import MemoryManager, MemoryStore
from .alarm_sounds import AlarmSounds
from .study import StudyStore, StudyWorker
from . import homework
from .loudness import clamp
from .mouth import BYTES_PER_S, NOTHING_SOUND, SR, STARTUP_SOUND, WAKE_SOUND, Mouth, user_sound  # noqa: F401
from .earshot import ASKS, Earshot
from .floor import Floor
from .checkup import Checkup
from .music import WAKE_HOLD_S, MusicPlayer
from .speech import LONG_ASK, SpeechStream
from .stt import LocalSTT, STTError
from .tts import ElevenLabsTTS, TTSRouter
from .vad import CHUNK as VAD_CHUNK
from .vad import Endpointer, StreamingVad
from .voiceid import NAME_MATCH, VoiceID, VoiceIDError
from .wakeword import WakeDetector
from .weather import Weather

log = logging.getLogger("buddy.hub")
SORRY = ["Sorry about that!", "Sorry, that was my alarm.", "Sorry about that."]
AS_I_WAS_SAYING = ["Sorry about that! As I was saying,", "Oh sorry, where was I? Right,",
                   "Sorry about that. Anyway, as I was saying,"]
YOU_WERE_SAYING = ["Oh sorry, you were saying?", "Sorry about that! What were you saying?", "Sorry! Go on, you were saying?"]
QUIET_INTENTS = ("off", "stop", "empty", "snooze", "error", "llm_error", "repeat", "carry_on", "more_memory")
# "One sec" is for real waits only. Dec 2026: at 1 s (then half a second) it came before almost every answer, and the
# answer then had to wait for it to finish: in 77 of 134 turns a finished answer sat waiting, 0.8 s in the middle case.
STILL_WORKING_AFTER_S = 3.0
# The sound language (Plan S 4b, soundset.py): a tick this soon after the end of speech when the answer isn't ready, then a
# quiet hum every HUM_EVERY_S while it works. Only when a sound set has been chosen; never over music.
ACK_AFTER_S, HUM_AFTER_S, HUM_EVERY_S = 0.3, 1.2, 1.2
_CORRECTING = re.compile(r"^\W*(no|nope|actually|i meant|that's (wrong|not)|not that|shorter|slower|quieter|louder|"
                         r"too (long|loud|fast|quiet)|a bit)\b", re.I)
# How sure the wake word must be to cut Buddy off mid-sentence (its own voice comes back through the mic).
CUT_IN_SCORE = 0.8
STUCK_THINKING_S = 150  # "thinking" for this long means something has gone wrong: give up and say so
# A morning alarm (or one with things to tell) that nobody answers rings again, this many times in all.
ALARM_TRIES, ALARM_AGAIN_MIN = 7, 5  # every 5 minutes for half an hour, then it's told as missed
# Kept on disk (data/events.jsonl), so "what happened at 8?" can be answered later. No conversation turns.
KEPT_EVENTS = {"alarm_fired", "alarm_stopped", "alarm_missed", "alarm_again", "reminder_missed", "paused_for_alarm",
               "resumed_after_alarm", "error", "stuck", "check_ran", "interrupted",
               "false_cut_in"}
INSTANT_AFTER_MS = 250  # a plain built-in command ("louder", "what time is it"), heard whole: answer after this much quiet (Plan S 7c)
# On their own these are the start of something ("No, I said...", "Wait, make it nine"), not all of it.
_OPENER = re.compile(r"^\W*(?:no|nah|wait|actually|well|okay|ok|right|so|um+|uh+|oh|and|but|yeah)\W*$", re.I)
WORDS_AFTER_MS = 60  # the first hint of quiet: write the words down (on this Mac, free)
LONG_SPEECH_S = 3.0  # longer than this takes a while to write down, so not in the gaps between words: it'd be in the way
UNMARKED_AFTER_MS = 250  # the same, for words with no full stop or question mark on the end
EARLY_AFTER_MS = 125  # still quiet: start Claude on them (it's dropped if they carry on)
FINISHED_AFTER_MS = 450  # a plainly finished question or command: answer after this much quiet, not the full pause
A_DAY_S = 24 * 3600  # how long a job's question or result waits for a good moment
ASK_IF_FOR_ME_WITHIN_S = 90  # two "not for me" lines this close together: ask rather than ignore again
STILL_WORKING = ["One sec.", "Hmm, one sec.", "Just a sec."]
_ASKING = re.compile(r"\?\s*$|^\W*(who|what|when|where|which|why|how|is|are|was|were|does|do|did)\b", re.I)
_TELLING = re.compile(r"^\W*(can you|could you|will you|would you|please|set|play|turn|put|make|add|remind|tell|"
                      r"text|email|call|message|check|find|book|show|start|stop|change)\b", re.I)


# Plan S 4f: what an unknown voice can say over Buddy to stop it (after Buddy's own sound has been taken out of the mic).
STOP_OVER_BUDDY = re.compile(r"^\W*(?:(?:hey )?buddy[, ]*)?(?:(?:ok(?:ay)?|right|please|um+|uh+)[, ]*)*"
                             r"(?:stop|be quiet|quiet|shut up|enough|hold on|wait|hang on|pause|cancel|that's enough)"
                             r"(?:\W+(?:please|it|that|talking|now|buddy|a (?:sec|second|moment)))*\W*$", re.I)
BARGE_ONLY_ECHO_DB = -14.0  # after cleaning, this far under what the mic heard: nothing but Buddy's own voice is left


async def barge_clean(echo_ref, audio: np.ndarray, enabled: bool = True) -> "tuple[np.ndarray, bool, float]":
    """(the sound with Buddy's own voice taken out, whether that worked, how loud what's left is against the raw sound in dB)."""
    if echo_ref is None or not enabled or not echo_ref.recent() or len(audio) < SR // 2:
        return audio, False, 0.0
    pcm16 = np.asarray(audio, dtype=np.int16)
    try:
        out, info = await asyncio.to_thread(echo_ref.clean, pcm16)
    except Exception:  # noqa: BLE001 - the raw sound is always good enough to carry on with
        log.warning("echo removal failed (barge-in)", exc_info=True)
        return audio, False, 0.0
    if info.get("lag") is None:
        return audio, False, 0.0
    raw = float(np.mean(pcm16.astype(np.float64) ** 2)) + 1e-9
    left = float(np.mean(out.astype(np.float64) ** 2)) + 1e-9
    return out, True, float(10 * np.log10(left / raw))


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



def said_no(judge: "asyncio.Task | None") -> bool:
    """The "was that said to me?" check is in, and it said no."""
    return bool(judge is not None and judge.done() and not judge.cancelled() and not judge.exception()
                and judge.result() is False)


def drop_early(begun: dict) -> None:
    """Thrown away: what was begun on words that turned out not to be the final ones."""
    if begun.get("head") is not None:
        begun["head"].drop()
    if begun.get("judge") is not None:
        begun["judge"].cancel()


class Session(Mouth):
    def __init__(self, hub: "Hub", ws: WebSocket, role: str, name: str):
        self.hub = hub
        self.ws = ws
        self.role = role
        self.name = name
        self.id = f"{role}-{name}-{id(self) % 10000}"
        self.connected_at = time.time()
        self.send_lock = asyncio.Lock()
        self.state = "idle"
        self.echo = EchoReference()  # what was sent to the radio, to take back out of what the mic hears (Plan S 2b)
        self.out_rate = 16000  # the rate of the sound being sent now
        self.duck_until = 0.0  # monotonic time until which the music stays ducked (a wake, Plan S 2a)
        self.held_at = -1
        self.hands_free = role == "device"
        self.detector: WakeDetector | None = None
        self.vad: StreamingVad | None = None
        self.preroll: collections.deque = collections.deque()
        self.preroll_samples = 0
        self.vad_history: collections.deque = collections.deque(maxlen=int(3.0 * SR / VAD_CHUNK))
        self.capture: list[np.ndarray] = []
        self.endpointer: Endpointer | None = None
        self.silent: str | None = None  # listening without telling anyone: "wake" | "context" | "room"
        self.quietly = False
        self.mentioned = False  # the wake word fired somewhere inside the sentence being captured
        self.wake_id = ""  # the wake log entry (wake_log.jsonl) for the listen in progress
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
        self.soft_from = 0.0  # when the quiet listen after an answer began (mouth.stay_nearby)
        self.earshot = Earshot()  # the last five minutes, for "did you hear that?" (memory only)
        self.begun: asyncio.Task | None = None  # what was begun on the early words (Hub.begin_early)
        self.begun_n = 0  # ... how many times in this listen
        self.head = None  # Claude's head start on this turn, if the words didn't change (headstart.py)
        self.early_judge: asyncio.Task | None = None  # "was that for me?", asked early, the same way
        self.reply_task: asyncio.Task | None = None  # the answer being worked out (cancelled if cut off)
        self.sound_until = 0.0  # a sound effect is playing until then
        self.woken = False  # this listen started with "hey buddy" (not a follow-up)
        self.cut_in = False  # this listen started by cutting in while Buddy talked
        self.sent_peak = 0  # the loudest sample sent to the board for the sound now playing
        self.silent_replies = 0  # replies in a row that played as all zeros (nothing reached the radio)
        self.mic_seen_at = 0.0  # when the last block of mic sound arrived...
        self.mic_live_at = time.time()  # ...and when one last had any sound in it (all zeros = a wiring problem)
        self.heard_unsure: tuple = ()  # the words the ears doubted, for the brain (unclear.py)
        self.heard_conf = None  # how sure the ears were of the last turn's words
        self.turn_notes: list[str] = []  # what Buddy quietly changed on the way (for /turns)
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
        self.thinking_since: float | None = None
        self.floor = Floor(hub, self)  # whose turn it is to talk (floor.py)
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
        self.remote_times: collections.deque = collections.deque(maxlen=40)  # quiet checks over music

    # ---------- sending ----------
    async def send_json(self, msg: dict) -> None:
        if msg.get("rate") and "seq" in msg:  # the start of a sound: its sample rate (for the echo filter's copy)
            self.out_rate = int(msg["rate"])
            self.sent_peak = 0  # (and the loudest sample of it sent so far, to compare with what the board played)
        try:
            async with self.send_lock:
                await self.ws.send_text(json.dumps(msg))
        except Exception:  # noqa: BLE001 - a dead socket is handled by the receive loop
            pass

    async def send_audio(self, seq: int, pcm: bytes) -> None:
        try:
            self.echo.add(pcm, self.out_rate)  # what the radio is about to play: the mic will hear it again
            if len(pcm) > 1:
                self.sent_peak = max(self.sent_peak, int(np.abs(np.frombuffer(pcm[:len(pcm) - len(pcm) % 2], "<i2")).max()))
        except Exception:  # noqa: BLE001 - keeping a copy must never get in the way of playing it
            log.debug("couldn't keep a copy of the sound for echo removal", exc_info=True)
        async with self.send_lock:
            await self.ws.send_bytes(bytes([seq]) + pcm)

    async def set_state(self, state: str, force: bool = False) -> None:
        self.quietly = False  # anything announced is no longer just a quiet check
        if state == self.state and not force:
            return
        self.state = state
        await self.send_json({"type": "state", "state": state})
        await self.hub.broadcast_ui({"type": "event", "kind": "state", "session": self.id,
                                     "role": self.role, "state": state}, exclude=self)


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
                    heard = await self._without_music(piece)  # wake word and pauses are judged with the music taken out
                    wake, probs = await asyncio.to_thread(
                        self._analyze, heard, run_wake, float(s["wake_threshold"]), float(s["wake_verify_threshold"]))
                    await self._on_audio(piece, wake, probs)
            except Exception:  # noqa: BLE001
                log.exception("audio processing failed")

    async def _without_music(self, piece: np.ndarray) -> np.ndarray:
        """While the radio is playing (music or Buddy's voice) the mic hears it too, and "hey buddy" gets lost under it.
        Buddy knows exactly what it sent the radio, so that is taken out before listening for the wake word or for the end of a
        sentence (echo_live.py: it keeps learning the room for as long as the music lasts). The recording itself stays as heard.
        Any trouble, or no clear echo found: the slice is used as it came."""
        ref = getattr(self, "echo", None)
        if ref is None or not self.hub.settings.get("echo_removal", True):
            return piece
        live = getattr(self, "live_echo", None)
        if live is None or live.ref is not ref:
            live = self.live_echo = LiveCleaner(ref)
        try:
            out = await asyncio.to_thread(live.feed, np.asarray(piece, dtype=np.int16))
        except Exception:  # noqa: BLE001 - the raw sound is always good enough to carry on with
            log.warning("couldn't take the music out of the mic", exc_info=True)
            self.live_echo = None
            return piece
        now = time.monotonic()
        if self.hub.music.active and now - getattr(self, "_echo_said", 0.0) > 60:  # so it can be seen how well it's going
            self._echo_said = now
            log.info("hearing over the music: %s", f"{live.db:.0f} dB of it taken out, {live.lag * 1000 // SR} ms behind"
                     if live.lag is not None else "can't find it in the mic")
        return out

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
        self.mic_seen_at = now
        if pcm.any():
            self.mic_live_at = now
        self.level_db = max(self.level_db - 3, rms_dbfs(pcm))
        if now - self.last_level_push > 0.25:
            self.last_level_push = now
            score = self.detector.take_peak() if self.detector else 0.0
            await self.hub.broadcast_ui({"type": "event", "kind": "level", "session": self.id,
                                         "db": round(self.level_db, 1), "wake": round(score, 3)})

        if self.role == "device" and self.hands_free and self.state != "speaking" and self.call is None and not self.mic_test:
            if self.hub.settings["earshot_on"] and not self.hub.music.active and self.hub.voiceid_knows_someone():
                self.earshot.feed(pcm, bool(probs) and max(probs) > 0.5)
            elif self.earshot.pieces:
                self.earshot.clear()
        if (self.state == "idle" or self.silent == "soft") and self.call is None and self.hands_free and not self.hub.music.active:
            self.hub.guard.feed(len(pcm) / SR, bool(probs) and max(probs) > 0.5)  # people chatting? a video?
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
            if result == "end" and self._hold_for_more():
                result = None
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
        if wake is not None and self.state == "speaking" and (wake.score < CUT_IN_SCORE or self._saying_own_name()):
            wake = None  # its own voice, not a clear "hey buddy": don't cut itself off
        if wake is not None:
            quiet = self._quiet_before()
            hub = self.hub
            sure_at = hub.sure_at()
            sure = wake.score >= sure_at
            log.info("hey buddy heard: score %.2f, %s, room %s", wake.score, "sure" if sure else "not sure",
                     "quiet" if quiet else "not quiet")
            if self.state == "idle" and not self.ringing:
                # Plan A (Buddy 2): the rules live in wakeguard.py, and every decision is written down with its reason.
                mood = hub.guard.mood()
                dec = forbuddy.decide_wake(hub.clues(score=wake.score, quiet=quiet), mood, sure_at=sure_at)
                action, reason = dec.verdict, dec.reason
                if action != "wake" and action != "ignore" and not self._verify_allowed(now, quiet):
                    action, reason = "ignore", "too many checks in a short time"
                wid = hub.wakes.add(score=round(wake.score, 3), quiet=quiet, strict=mood.strict,
                                    manual=mood.manual, mood=mood.why, evening=mood.evening,
                                    kind=action.replace("listen_", ""), decision=action, reason=reason,
                                    clues=dec.clues)
                if action == "ignore":
                    return
                self.wake_id = wid
                if action != "wake":
                    # Not sure (or a clear one in a noisy room): no noise, no light. Listen quietly; the words decide.
                    self.verify_times.append(now)
                    kind = action.replace("listen_", "")
                    await self.start_listening(preroll_s=2.2 if quiet else 3.0, silent=kind, earcon=False)
                    self.mentioned = kind == "context"
                    if kind == "context":
                        # A clear "hey buddy" in a room that isn't quiet (the TV, people talking: most evenings).
                        # Dec 2026: it answered but never made its noise then, so it seemed to be in a quiet mood.
                        hub._soon(self.wake_sound_once())
                    return
            # Over music the room is never quiet: a clear "hey buddy" there gets the light and the dip at once.
            if (wake.confident and (quiet or self.state == "speaking" or (sure and hub.music.active) or
                                    (self.state == "idle" and not self.ringing))
                    and (self.state in ("idle", "speaking") or self.ringing)):
                was_off = self.state == "idle" and not self.ringing
                self.duck_until = time.monotonic() + WAKE_HOLD_S  # Plan S 2a: the music is down before anything else
                await hub.broadcast_ui({"type": "event", "kind": "wake", "session": self.id,
                                        "score": round(wake.score, 3), "confident": True})
                if self.state == "speaking":
                    log.info("cut off: heard \"hey buddy\" while talking (score %.2f)", wake.score)
                    await self.stop_speaking()
                if self.ringing:
                    await self.send_json({"type": "alarm_stop"})
                hub.set_awake(True)
                hub.guard.woke()
                if was_off:
                    hub._soon(self.wake_sound())  # only when Buddy was off (not when cutting in)
                await self.start_listening(preroll_s=0.8, earcon=True)
                self.woken = was_off  # cutting in isn't waking it: no "didn't hear you" sound
                self.cut_in = not was_off and not self.ringing
                return
        if (self.role == "device" and self.state == "idle" and not self.ringing and now >= self.quiet_until
                and self.hub.music.active and self.hub.settings.get("music_remote", True) and self.hub.awake
                and (self.hub.voiceid_knows_someone() or self.hub.music_follow_window())
                and probs and max(probs) > 0.7 and self._remote_allowed(now)):
            # Music on: someone talking might be "stop", "next" or "turn it down" without "hey buddy". A quiet check
            # (the music carries on); only their own voice saying a music command counts (Hub.process_audio).
            await self.start_listening(preroll_s=0.5, silent="remote", earcon=False, no_speech_s=2.0)
            return
        if (self.role == "device" and self.state == "idle" and not self.ringing and now >= self.quiet_until
                and not self.hub.music.active  # the singer isn't talking to Buddy: only "hey buddy" over music
                and self.hub.room_listening_active() and probs and max(probs) > 0.6):
            await self.start_listening(preroll_s=0.6, silent="room", earcon=False, no_speech_s=3.0)

    def _maybe_transcribe_early(self) -> None:
        """At the first short pause, start writing down what's been said so far. If they don't carry on,
        the words are ready the moment the end-of-speech wait is over; if they do, it's thrown away."""
        ep, s = self.endpointer, self.hub.settings
        if not (ep and ep.started and s["early_transcribe"]) or not self.capture:
            return
        quiet_ms = ep.silent_run * ep.chunk_s * 1000
        if quiet_ms < (WORDS_AFTER_MS if ep.speech_seconds < LONG_SPEECH_S else EARLY_AFTER_MS):
            return
        if self.early and self.early["speech_chunks"] == ep.speech_chunks:
            if quiet_ms >= EARLY_AFTER_MS and self.early["task"].done():
                self._think_early(self.early)
            return  # already started on exactly this
        if quiet_ms < EARLY_AFTER_MS and self.early and not self.early["task"].done():
            return  # one at a time: the gaps between words come thick and fast
        if self.early:
            self.early["task"].cancel()  # an earlier pause: they carried on talking after it
        audio = np.concatenate(self.capture)
        self.early = {"speech_chunks": ep.speech_chunks, "samples": len(audio), "audio": audio, "thought": False,
                      "task": asyncio.create_task(self.hub.stt.transcribe(audio, "", ep.speech_seconds))}
        early = self.early
        early["task"].add_done_callback(lambda t: self._think_early(early))

    HEAD_STARTS = 3  # per listen: someone who pauses a lot doesn't send Claude off again at every pause

    def _think_early(self, early: dict) -> None:
        """The words so far are written down and they're still quiet: begin on the answer while making sure they've
        finished. It's only used if the final words are the same."""
        t, ep = early["task"], self.endpointer
        if (early is not self.early or early["thought"] or ep is None or ep.speech_chunks != early["speech_chunks"]
                or ep.silent_run * ep.chunk_s * 1000 < EARLY_AFTER_MS or t.cancelled() or t.exception() or self.silent not in (None, "soft")
                or self.begun_n >= self.HEAD_STARTS or not self.hub.settings["head_start"]):
            return
        text, audio = str(t.result()).strip(), early["audio"]
        doubted = getattr(t.result(), "unsure", ())
        if text[-1:] not in (".", "?", "!"):  # the ears didn't hear it end: give it a little longer, then begin anyway
            if ep.silent_run * ep.chunk_s * 1000 < UNMARKED_AFTER_MS or len(text.split()) < 3:
                return
        early["thought"] = True
        if trails_off(text):
            return  # not a whole sentence yet
        self.begun_n += 1
        self.drop_begun()
        self.begun = asyncio.create_task(self.hub.begin_early(self, text, audio, self.silent == "soft", self.follow_up, doubted))

    def drop_begun(self) -> None:
        """Whatever was begun early isn't wanted."""
        task, self.begun = self.begun, None
        head, self.head = self.head, None
        judge, self.early_judge = self.early_judge, None
        if task is not None:
            task.add_done_callback(lambda t: None if t.cancelled() or t.exception() else drop_early(t.result()))
        if head is not None:
            head.drop()
        if judge is not None:
            judge.cancel()

    OPENER_S = 0.4  # extra wait after "no", "wait", "actually" on their own: there's usually more
    HALF_SENTENCE_S = 1.2  # Plan S 2e: extra wait when the words so far stop on "my", "to", "the"...

    def _hold_for_more(self) -> bool:
        """They've gone quiet, but the words so far stop on a joining word ("remind me to call my"): wait a little longer
        (once per stretch of talking) before deciding they've finished. The thinking light stays off meanwhile."""
        ep, early = self.endpointer, self.early
        if (self.silent not in (None, "soft") or not early or not early["task"].done() or early["task"].cancelled()
                or early["task"].exception() or early["speech_chunks"] != ep.speech_chunks
                or ep.speech_chunks == self.held_at):
            return False
        text = early["task"].result()
        opener = bool(_OPENER.match(text)) and self.follow_up != "question"
        if not opener and not trails_off(text):
            return False
        self.held_at = ep.speech_chunks
        ep.hold(int((self.OPENER_S if opener else self.HALF_SENTENCE_S) * 1000))
        return True

    def _said_it_all(self) -> bool:
        """The words so far are a whole question or command and they've gone quiet: no need to wait any longer. A plain
        built-in command (one the rules answer by themselves) needs less quiet than a question for Claude."""
        ep, early = self.endpointer, self.early
        if (self.silent not in (None, "soft") or self.hub.conv.pending or not early or not early["task"].done()
                or early["task"].cancelled() or early["task"].exception()
                or early["speech_chunks"] != ep.speech_chunks):
            return False
        text = early["task"].result()
        quiet_ms = ep.silent_run * ep.chunk_s * 1000
        if quiet_ms < INSTANT_AFTER_MS:
            return False
        if _OPENER.match(text) and self.follow_up != "question":
            return False  # "No, I said Austria": the pause after "no" isn't the end
        plain = self._plain_command(text) and str(text).strip()[-1:] in (".", "?", "!")  # the ears heard it end
        if quiet_ms < FINISHED_AFTER_MS and not plain:
            return False
        return plain or finished(text, asked=self.follow_up == "question")

    def _plain_command(self, text: str) -> bool:
        """Would a built-in rule answer these exact words, with no model? ("louder", "stop", "what time is it")"""
        try:
            said = intents.fix_heard(intents.strip_wake(str(text)))
            it = intents.match(said, self.hub.brain.now(), {})
            return bool(it and it.name != "help" and intents.instant(it.name, said))
        except Exception:  # noqa: BLE001 - when in doubt, wait the normal time
            return False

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
        """While Buddy talks: someone talking over it for over half a second cuts it off (no "hey buddy" needed if it's a
        voice Buddy knows). Its own voice comes back through the mic too: before Plan S 4f only a saved voice could cut in.
        Now, when the Mac knows what it is sending the radio (echo.py), that sound is taken out first, and what's left can
        stop Buddy if it says "stop", "quiet" or "hey buddy"."""
        s = self.hub.settings
        if not (s["barge_in"] or s["sci_fi"]) or getattr(self, "playing_file", False):
            return  # (a recording being played, the Buddy 2 opening, is never cut into by the sound of itself)
        echo_ref = getattr(self, "echo", None)
        can_clean = bool(echo_ref is not None and s.get("echo_removal", True) and echo_ref.recent())
        if not (self.hub.voiceid.people or can_clean):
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
        cleaned, cleaned_ok, left_db = audio, False, 0.0
        try:
            cleaned, cleaned_ok, left_db = await barge_clean(getattr(self, "echo", None), audio,
                                                             self.hub.settings.get("echo_removal", True))
            if cleaned_ok and left_db < BARGE_ONLY_ECHO_DB:
                who, sure, words = {}, False, None  # all that came back was Buddy's own voice: nothing to look at
            else:
                who = await self.hub.who_spoke(cleaned)
                sure = float(who.get("score", 0)) >= float(self.hub.settings["voice_id_threshold"]) + 0.05
                words = None
                if self.state == "speaking" and ((who.get("name") and sure) or cleaned_ok):
                    # A voice it knows isn't enough (Dec 2026: it still cut itself off with nobody talking): the words too.
                    try:
                        words = await self.hub.stt.transcribe(cleaned, "", len(cleaned) / SR)
                    except Exception as e:  # noqa: BLE001
                        log.info("couldn't check the words said over me: %s", e)
        finally:
            self.barge_checking = False
        said_new = bool(words) and intents.says_something_new(words, self.speaking_text)
        known = bool(who.get("name") and sure and (words is None or said_new))
        # An unknown voice can still stop it, but only by saying so plainly, once the echo is out of the sound.
        by_word = bool(cleaned_ok and said_new and STOP_OVER_BUDDY.search(intents.strip_wake(words or "") or words or ""))
        if (known or by_word) and self.state == "speaking":
            by = who.get("name") or "someone"
            log.info("cut off: %s talked over me (score %.2f): %r", by, who.get("score", 0), words)
            self.hub.record("interrupted", session=self.id, by=by, score=who.get("score"), words=words or "",
                            cleaned=cleaned_ok)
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

    def _remote_allowed(self, now: float) -> bool:
        """Quiet checks over the music for a command: at most one every 3 s and 20 a minute, so a chat over the music
        doesn't keep the Mac transcribing."""
        recent = [t for t in self.remote_times if now - t < 60]
        if (recent and now - recent[-1] < 3) or len(recent) >= 20:
            return False
        self.remote_times.append(now)
        return True

    def _verify_allowed(self, now: float, quiet: bool = False) -> bool:
        """A limit on silent checks, so a TV saying "buddy-ish" things can't keep Buddy busy. Dec 2026: in a quiet room
        it threw away a second try a few seconds after the first ("too many checks in a short time", score 0.59),
        and that was someone trying again. A quiet room has no TV going, so there the gap doesn't apply."""
        recent = [t for t in self.verify_times if now - t < 3600]
        if recent and now - recent[-1] < 4 and not quiet:
            return False
        return len(recent) < 300

    # ---------- listening ----------
    async def start_listening(self, preroll_s: float = 0.0, silent: str | None = None, earcon: bool = True,
                              ptt: bool = False, no_speech_s: float = 6.0, ignore_s: float = 0.0) -> None:
        s = self.hub.settings
        self.silent = silent
        self.quietly = bool(silent)  # a quiet check: the music carries on through it
        self.mentioned = False
        self.captured = 0
        self.woken = False  # set right after, if "hey buddy" started this listen
        self.cut_in = False
        self.follow_up = ""  # this listen is Buddy waiting for a reply ("question" or just "after" it spoke)
        self.begun_n = 0
        self.drop_begun()
        self.held_at = -1  # speech_chunks when the pause was last stretched for a half-sentence (2e)
        if self.early:
            self.early["task"].cancel()
        self.early = None
        self.ptt = ptt
        pre = self._take_preroll(preroll_s) if preroll_s else np.zeros(0, dtype=np.int16)
        self.capture = [pre] if len(pre) else []
        # Listening for real (the light is on): a quieter voice still counts. Silent captures (checking
        # room talk) keep the stricter default so the TV or the radio doesn't keep them going.
        # Dec 2026: a quiet "hey buddy" in a quiet room, then a pause for the noise, timed out as "nobody said anything"
        # (the stricter 0.5 never heard it start). A quiet room's check ("wake") listens as keenly as a real listen.
        keen = min(0.5, max(0.1, float(s["listen_sensitivity"])))
        on = 0.5 if (silent and silent not in ("wake", "soft")) else keen
        self.endpointer = Endpointer(silence_ms=int(s["end_of_speech_ms"]), no_speech_s=no_speech_s,
                                     max_s=float(s["max_listen_s"]) + preroll_s, on=on, off=0.35, keep=0.5,
                                     ignore_s=max(ignore_s, self.sound_until - time.monotonic()),
                                     # Real listening gives long sentences room; silent room checks stay strict.
                                     patience_start_s=0.0 if silent not in (None, "soft") else float(s["patience_start_s"]),
                                     patience_ramp_s=float(s["patience_ramp_s"]),
                                     patience_cap_ms=int(s["patience_cap_ms"]))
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
        audio, early = await self._without_echo(audio, early)
        if reason == "timeout" or len(audio) < SR * 0.3:
            if self.wake_id:
                self.hub.wakes.update(self.wake_id, words="", answered=False, why="nobody said anything after it")
                self.wake_id = ""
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
            if silent == "soft":
                await self.stay_nearby()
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

    async def _without_echo(self, audio: np.ndarray, early):
        """Plan S 2b: if the radio was playing while this was said, subtract what was sent from what the mic heard. Then
        the early transcript (written from the raw sound) no longer fits, so the cleaned sentence is transcribed afresh."""
        self.echo_info = {}
        if not self.hub.settings.get("echo_removal", True) or not self.echo.recent():
            return audio, early
        try:
            live = getattr(self, "live_echo", None)
            cleaned = live.matching(np.asarray(audio, dtype=np.int16)) if live is not None else None
            if cleaned is not None:  # already done as it came in, by the filter that knows the room
                db = 20 * np.log10((np.sqrt(np.mean(np.square(audio, dtype=np.float64))) + 1) /
                                   (np.sqrt(np.mean(np.square(cleaned, dtype=np.float64))) + 1))
                info = {"lag": live.lag, "erle_db": round(float(db), 1)}
            else:
                cleaned, info = await asyncio.to_thread(self.echo.clean, audio)
        except Exception:  # noqa: BLE001 - the raw sound is always good enough to carry on with
            log.warning("echo removal failed", exc_info=True)
            return audio, early
        if info.get("lag") is None:
            return audio, early
        self.echo_info = {"echo_db": info["erle_db"], "echo_lag_ms": int(info["lag"] * 1000 / SR)}
        if float(info["erle_db"] or 0) < 1.0:
            return audio, early  # nothing of Buddy's was in there: the words already written down stand
        if early is not None:
            early.cancel()
        return cleaned, None

    # ---------- warm connections ----------


    # ---------- control messages ----------
    async def on_message(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "hello":
            self.info = {k: v for k, v in msg.items() if k != "type"}
            self.hub.check_board_limits(self, None)
            await self.hub.greet(self)
            self.hub._soon(self.hub.board_started(self, str(msg.get("reset") or "")))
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
                self.hub._soon(self.hub.sound_reached_the_radio(self, msg))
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
            fired = self.hub.alarm_fired(self, msg.get("id"), msg.get("kind"))
            if msg.get("kind") == "reminder":
                self.hub._soon(fired)  # it's spoken, and meanwhile this loop has to keep hearing the board
            else:
                await fired  # quick, and done before the "stopped" that follows it
        elif t == "alarm_stopped":
            self.hub._soon(self.hub.alarm_stopped(self, msg.get("id"), msg.get("reason", "button")))


class Hub:
    def __init__(self, settings: Settings, http=None, claude_http=None, stt=None):
        self.settings = settings
        d = settings.data_dir
        self.llm = ClaudeLLM(settings, claude_http)  # Buddy's brain
        self.groq = GroqLLM(settings, http)  # a free helper for small, non-personal text jobs
        self.launch = Launch(settings.data_dir)  # the Buddy 2 opening, played once
        self._launching = False
        self.ainews = AiNews(settings, http)  # the daily "anything new in AI?" look (no tokens)
        self.judge = ContextJudge(settings, self.llm)  # is room talk meant for Buddy? (rules, then a quick check)
        self.stt = stt or LocalSTT(settings)
        self.voiceid = VoiceID(settings.data_dir)  # knows who is speaking
        self.guard = wakeguard.Guard(settings)  # Plan A: the room's mood (quiet mode, company, a video, strikes)
        self.wakes = wakeguard.WakeLog(settings.data_dir)  # every wake decision and why (this Mac only)
        self.vocab = vocab.Vocabulary.load(settings.data_dir / "vocab.json")  # his own words (Plan S 3a), rebuilt nightly
        self.selfcheck = selfcheck.Store(settings.data_dir / "selfcheck.json")  # the 3am look-over (Plan S 5)
        self._warned: dict[str, float] = {}  # when each early warning was last given (Plan S 6)
        self.turns = turns.TurnBook(settings.data_dir / "turns.jsonl")  # the black box (Plan S 5): /turns
        self.misheard = misheard.MisheardStore(settings.data_dir / "misheard.json")  # heard -> meant pairs (Plan S 3b)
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
        self.brain.ainews = self.ainews
        self.brain.people_known = lambda: len(self.voiceid.people)
        self.brain.groq = self.groq
        self.brain.tts = self.tts
        self.inbox = Inbox(settings)
        self.brain.inbox_fn = self.inbox.recent
        self.brain.health_fn, self.brain.moment_fn = self.health_check, self.moment
        self.brain.rollback_fn = self.rollback  # "go back to the last version" (skills/release.py)
        self.brain.launch_ready_fn = self.launch.ready
        self.brain.guard, self.brain.wakes = self.guard, self.wakes
        self.brain.code_changed = lambda job: self._soon(self.broadcast_ui(
            {"type": "event", "kind": "code", "job": job["id"], "status": job["status"]}))  # "quiet mode", "why did you answer that?"
        self.brain.contacts = self.contacts
        self.line = TwilioLine(settings)
        self.brain.messenger = Messenger(settings, line=self.line)
        self.calls = Calls(self, self.line)
        self.asked_for_me_at = 0.0
        self.checkup = Checkup(settings)
        self.turns.checkup = self.checkup  # a thumbs-down on /turns files itself here
        self.brain.checkup = self.checkup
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
        self.online.music = self.music
        self.brain.say_later = self.say_later
        self.brain.nudge = self.nudge
        from .scifi import Lookout
        self.lookout = Lookout(self)
        self.reminders = Reminders(self)
        self.brain.on_missed = lambda: self.reminders.save() or self._soon(self.broadcast({"type": "missed", "on": bool(self.brain.missed)},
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
        if not self.vocab.words or time.time() - self.vocab.built_at > 20 * 3600:
            self._soon(self._build_vocab())
        asyncio.create_task(self.music.start())
        self.tasks.append(asyncio.create_task(self._morning_loop()))
        self._soon(self._offer_interrupted_jobs())
        self.reminders.load()  # what was missed before a restart
        self.tasks.append(asyncio.create_task(self._scheduler()))
        self.tasks.append(asyncio.create_task(self._housekeeping()))
        self.tasks.append(asyncio.create_task(self._inbox_loop()))
        self.tasks.append(asyncio.create_task(self._mail_loop()))
        self.tasks.append(asyncio.create_task(self._mac_video_loop()))
        self.tasks.append(asyncio.create_task(self.calls.warm_up()))
        if hasattr(self.stt, "warm"):
            asyncio.create_task(asyncio.to_thread(self.stt.warm))
        asyncio.create_task(asyncio.to_thread(self.voiceid.warm))
        asyncio.create_task(self.tts.eleven.refresh_quota())
        asyncio.create_task(self.weather.fetch())
        self.study_worker.start()
        if not self.settings["memory_sorted"]:
            asyncio.create_task(self._sort_memory_once())

    async def _build_vocab(self) -> None:
        try:
            self.vocab = await asyncio.to_thread(vocab.build, self)
        except Exception:  # noqa: BLE001 - no dictionary just means no corrections
            log.warning("couldn't build the dictionary", exc_info=True)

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
        s.floor.close()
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
        self.checkup.count(event, data)
        if event in KEPT_EVENTS:
            self._keep(entry)
        self._soon(self.broadcast_ui({"type": "event", "kind": "log", "entry": entry}))

    def _keep(self, entry: dict) -> None:
        path = self.settings.data_dir / "events.jsonl"
        try:
            if path.exists() and path.stat().st_size > 1_000_000:
                path.write_text("\n".join(path.read_text().splitlines()[-2000:]) + "\n")
            with path.open("a") as f:
                f.write(json.dumps(entry, default=str) + "\n")
        except OSError:
            log.warning("couldn't write %s", path)

    async def unstick(self, now: float | None = None) -> None:
        """A desk unit left on "thinking" (a hung request, a turn that died) is put back to idle."""
        now = now if now is not None else time.monotonic()
        for s in list(self.sessions.values()):
            if s.state != "thinking":
                s.thinking_since = None
            elif s.thinking_since is None:
                s.thinking_since = now
            elif now - s.thinking_since > STUCK_THINKING_S:
                s.thinking_since = None
                log.warning("stuck in thinking for %ds: giving up", STUCK_THINKING_S)
                self.record("stuck", session=s.id, turn_running=s.turn_running)
                if s.reply_task and not s.reply_task.done():
                    s.reply_task.cancel()
                await s.set_state("idle", force=True)
                self._soon(self.announce(s, "Sorry, I got stuck on that one. Ask me again.", urgent=True,
                                         give_up_s=30))

    async def greet(self, s: Session) -> None:
        await s.send_json({"type": "hello_ack", "server_time": int(time.time()), "volume": self.brain.volume,
                           "name": self.settings["assistant_name"], "session": s.id,
                           "mic_shift": int(self.settings["device_mic_shift"]),
                           "keep_awake": int(self.settings["radio_keep_awake_minutes"]),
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

    async def play_launch(self, s: Session) -> bool:
        """The Buddy 2 opening, when asked for ("introduce v2"). It waits its turn like everything else Buddy says
        (floor.py), and asking twice quickly doesn't play it twice over."""
        if self._launching or not self.launch.ready():
            return False
        self._launching = True
        try:
            log.info("the Buddy 2 opening: playing")
            # It IS the answer to what was just asked, so it plays here and now (not as news waiting for a quiet moment).
            self.conv.add("assistant", launch.TEXT, "(This was my Buddy 2 opening: a big recording they asked me to play.)")
            await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant",
                                     "text": launch.TEXT})
            await s.speak_file(str(self.launch.path), launch.TEXT)
            task = getattr(s, "speak_task", None)
            said = not (task is not None and task.cancelled())
            self.record("opening", played=bool(said), session=s.id)  # shows on /turns and the log either way
            if not said:
                log.warning("the Buddy 2 opening was asked for but not played (cut off, or no good moment within 60 s)")
            if said:
                self.launch.mark_played()
                state = self._morning_state()
                state["version_said"] = version.UPDATE_NUMBER  # it has said it: no need to mention the update again
                self._save_morning(state)
                log.info("the Buddy 2 opening was played")
            return bool(said)
        finally:
            self._launching = False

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

            async def news() -> bool:
                if self.ainews.state.get("day") != self.brain.now().date().isoformat():
                    await self.ainews.refresh()
                return True

            await asyncio.gather(step("weather", weather()), step("claude", self.llm.warm()),
                                 step("voice", voice()), step("news", news()))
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
        self._soon(self.deliver_ai_news(s))  # the first switch-on of the day: anything new in AI?
        return results

    # ---- 1.4: check yourself, and the morning / evening moments (data only: no Claude, no tokens) ----
    RESTART_REASONS = {"crash": "it crashed", "watchdog": "it got stuck and its watchdog reset it",
                       "brownout": "its power dipped, so check the USB power supply and cable"}

    async def board_started(self, s: Session, reason: str) -> None:
        """The desk unit says why it started. Switching on and restarts you asked for are normal; a crash is not."""
        why = self.RESTART_REASONS.get(reason)
        if why:
            await self.warn("restart", f"The desk unit restarted by itself: {why}.")

    async def sound_reached_the_radio(self, s: Session, msg: dict) -> None:
        """Every reply says the loudest sample that went to the amplifier. A spoken reply that is all zeros twice running
        means no sound is leaving the board: it can't tell you out loud, so the page and this morning's summary do."""
        if "peak" not in msg or s.role != "device" or s.sent_peak < 1000:  # (only when real sound was sent)
            return
        s.silent_replies = s.silent_replies + 1 if int(msg.get("peak") or 0) == 0 else 0
        if s.silent_replies >= 2:
            await self.warn("no_sound", "The last two things I said never reached the radio: nothing came out of the "
                                        "desk unit's speaker output. Check the radio cable and the amplifier's wires.", speak=False)

    async def check_mic_alive(self) -> None:
        for f in selfcheck.mic_finding([x for x in self.sessions.values() if x.role == "device"]):
            await self.warn("mic", f.detail[:1].upper() + f.detail[1:] + ".")

    def set_test_mode(self, on: bool) -> bool:
        """Test mode: Buddy speaks with the free offline voice only, so testing costs no ElevenLabs credits. It lasts until
        you switch it off or Buddy restarts (it is never saved)."""
        self.settings.set_temporary("tts_engine", "piper", on=on)
        self.record("test_mode", on=on)
        self._soon(self.broadcast({"type": "settings"}))
        return on

    def night_check(self) -> None:
        """Quieter at night (night.py): lowers the volume when night starts, and brings it back a step at a time."""
        s = self.settings
        hour = self.brain.now().hour
        volume, saved = night.plan(hour, int(s["volume"]), int(s["night_saved_volume"]), int(s["night_volume"]),
                                   int(s["night_from"]), int(s["night_until"]), self.brain.now().minute)
        if (volume, saved) != (int(s["volume"]), int(s["night_saved_volume"])):
            s.update({"volume": volume, "night_saved_volume": saved})  # (the board is told by the settings change)
            self.record("night_volume", volume=volume, kept=saved)

    WARN_EVERY_S = 6 * 3600  # the same early warning is not repeated for this long

    async def warn(self, kind: str, text: str, speak: bool = True) -> bool:
        """An early warning (Plan S 6): shown on the page and logged always; spoken only when someone is about and it
        isn't the quiet hours, otherwise kept for this morning's summary. Each kind at most once every few hours."""
        now = time.time()
        if now - self._warned.get(kind, 0.0) < self.WARN_EVERY_S:
            return False
        self._warned[kind] = now
        self.record("warning", kind=kind, text=text)
        await self.broadcast_ui({"type": "event", "kind": "warning", "text": text})
        s = next(iter(self.devices()), None)
        if speak and s is not None and self.awake and not s.evening_quiet():
            if await self.announce(s, text, note="(An early warning about myself, said on my own.)"):
                return True
        self.selfcheck.add_problem(text)
        return True

    def rollback(self) -> bool:
        """Put the last kept version back and restart (server/rollback.sh). False: nothing kept to go back to."""
        from .skills.release import start_rollback
        started = start_rollback(self.settings.data_dir)
        self.record("rollback_started" if started else "rollback_none")
        return started

    async def health_findings(self) -> list:
        import shutil
        eleven = getattr(self.tts, "eleven", None)
        q = getattr(eleven, "quota", None) or {}
        try:
            free = shutil.disk_usage(str(self.settings.data_dir)).free / 1e9
        except OSError:
            free = None
        internet = await self._online()
        return health.check(
            claude=self.llm.status(), groq=self.groq.status(),
            eleven={"status": getattr(eleven, "quota_status", None), "limit": q.get("limit"), "used": q.get("used")},
            desk_units=len(self.devices()), disk_free_gb=free, internet=internet,
            inbox=("I can't watch your inbox until you add the Gmail app password in settings"
                   if self.settings["inbox_on"] and self.inbox.missing() else ""))

    async def health_check(self) -> str:
        return health.spoken(await self.health_findings())

    async def run_selfcheck(self) -> "selfcheck.Report":
        """The 3am look-over (selfcheck.py). Saved; only spoken in the morning, and only if something is wrong."""
        found = list(await self.health_findings())
        found += selfcheck.mic_finding([x for x in self.sessions.values() if x.role == "device"])
        found += selfcheck.board_findings(self.board_health())
        sp = getattr(self.music, "spotify", None)
        ctl = getattr(sp, "control", None)
        linked_before = (self.settings.data_dir / "spotify.json").exists()
        found += selfcheck.spotify_finding(bool(ctl is not None and linked_before
                                                and self.settings.get("music_source", "spotify") == "spotify"),
                                           bool(ctl is not None and ctl.connected))
        slow = scorecard.slow_problem(self.settings.data_dir)
        if slow:
            found.append(health.Finding("speed", False, slow))
        found += await selfcheck.replay(self.settings.data_dir)
        report = selfcheck.build(found)
        self.selfcheck.save(report)
        self.record("selfcheck", problems=report.problems)
        return report

    async def deliver_selfcheck(self) -> bool:
        """This morning, say what the overnight check found (nothing at all if it was all well)."""
        text = self.selfcheck.pending()
        s = next(iter(self.devices()), None)
        if not text or s is None or not self.awake:
            return False
        if await self.announce(s, text, note="(This was my overnight self-check, said on my own.)"):
            self.selfcheck.mark_told()
            return True
        return False

    async def _online(self) -> bool | None:
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection("1.1.1.1", 443), timeout=3)
            w.close()
            return True
        except (OSError, asyncio.TimeoutError):
            return False

    def _voice_share_ok(self) -> bool:
        q = getattr(getattr(self.tts, "eleven", None), "quota", None) or {}
        return moments.voice_ok(q.get("limit"), q.get("used"))

    async def moment(self, kind: str) -> str:
        """Today's (or tomorrow's) rundown from what's already known. "" if there's nothing to say."""
        from datetime import timedelta
        now = self.brain.now()
        day = now.date() if kind == "morning" else now.date() + timedelta(days=1)
        names = []
        for ts, a in self.alarms.upcoming(now.timestamp(), horizon_s=2 * 86400):
            when = self.alarms.now_local(ts)
            if when.date() == day and a.kind != "check":
                names.append(f"{a.label or a.kind} at {when.strftime('%-I:%M %p').replace(':00', '').lower()}")
        try:
            hw, _ = self.brain._homework_due()
        except Exception:  # noqa: BLE001
            hw = []
        state = self._morning_state()
        changed = ""
        if state.get("version_said") != version.UPDATE_NUMBER:
            changed = f"I've been updated to version {version.UPDATE_NUMBER}."
        return moments.build(kind, weather=self.weather_ready[1] if kind == "morning" and time.time() - self.weather_ready[0] < 6 * 3600 else "",
                             alarms=names, homework=hw, changed=changed,
                             ai_news=self.ainews.pending(now.date().isoformat()))

    async def deliver_evening_moment(self) -> bool:
        """Once a day, from 7pm, if someone's around and the voice credits aren't running low."""
        today = self.brain.now().date().isoformat()
        state = self._morning_state()
        if state.get("evening_day") == today or not self.awake or not self.settings["moments_on"] or not self._voice_share_ok():
            return False
        s = next(iter(self.devices()), None)
        if s is None:
            return False
        if getattr(self.music, "active", False) or time.time() - self.conv.last_active < 60:
            return False  # music on, or a chat just now (20 Dec 2026: it cut in as Spotify started): try later
        text = await self.moment("evening")
        state["evening_day"] = today
        if not text:
            self._save_morning(state)
            return False
        text = moments.unprompted(text)  # said on its own: it says why it's talking
        if await self.announce(s, text, note="(This was my evening rundown, said on my own.)"):
            state["version_said"] = version.UPDATE_NUMBER
            self._save_morning(state)
            self.ainews.mark_said(today)
            return True
        state.pop("evening_day", None)
        return False

    async def deliver_ai_news(self, s: "Session | None" = None) -> bool:
        """Say today's AI news once (on waking, or in the evening) if there is any. Costs no tokens."""
        today = self.brain.now().date().isoformat()
        text = self.ainews.pending(today)
        s = s or next(iter(self.devices()), None)
        if not text or s is None or not self.awake:
            return False
        if await self.announce(s, text, note="(This was my daily AI news, said on my own.)"):
            self.ainews.mark_said(today)
            return True
        return False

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

    def voiceid_knows_someone(self) -> bool:
        """Voice ID is on and knows at least one voice (so "only your voice" can be checked)."""
        return bool(self.settings["voice_id_on"] and self.voiceid.people and self.voiceid.installed())

    async def _heard_before(self, s: Session) -> str:
        """"Did you hear that?": the newest thing HE said in the last five minutes, before he asked. Nobody else's words
        are repeated, or even written down."""
        pieces = [p for d in ([s] if s.earshot.pieces else self.devices()) for p in d.earshot.newest()]
        for pcm in pieces:
            who = await asyncio.to_thread(self.voiceid.identify, pcm, float(self.settings["voice_id_threshold"]),
                                          float(self.settings["voice_trust_seconds"]))
            if not (who or {}).get("name"):
                continue
            try:
                text = str(await self.stt.transcribe(pcm, "", len(pcm) / SR)).strip()
            except STTError:
                return ""
            said = intents.strip_wake(text).strip()
            if len(said.split()) >= 2 and not ASKS.match(said):  # (the newest piece is him asking this)
                return said
        return ""

    MAYBE_BAND = 0.10  # this far under the threshold is "probably them", not a stranger
    STRANGER_MIN_S = 1.5  # less talking than this can't tell anyone apart, so nobody's called a stranger over it

    def known_voice(self, who: "dict | None") -> "bool | None":
        """True: a voice Buddy knows. False: clearly someone else. None: can't tell (voice ID is off, too few words, or
        close but not sure). Dec 2026: anything short of sure was treated as a stranger, so he was ignored, or asked who
        he was, in his own room."""
        if not who:
            return None
        if who.get("name"):
            return True
        if not who.get("best") and not who.get("score"):
            return None  # (too short to compare: "bit quieter" from him used to count as a stranger)
        score = float(who.get("score") or 0)
        if who.get("best") and score >= float(self.settings["voice_id_threshold"]) - self.MAYBE_BAND:
            return None
        return False

    def stranger(self, who: "dict | None") -> bool:
        """Clearly a different voice, with enough talking to be sure of it."""
        return (self.known_voice(who) is False and float(who.get("score") or 0) > 0 and not who.get("learning")
                and float(who.get("speech_s", 99)) >= self.STRANGER_MIN_S)

    async def begin_early(self, s: Session, text: str, audio: np.ndarray, soft: bool, follow_up: str,
                          unsure: tuple = ()) -> dict:
        """While Buddy waits to be sure they've finished: ask "was that for me?" and start Claude on the words so far."""
        out: dict = {"text": text, "judge": None, "head": None}
        if s.ringing or self.music.active:
            return out
        if soft:
            theirs = None
            if self.voiceid_knows_someone():
                who = await asyncio.to_thread(self.voiceid.identify, audio, float(self.settings["voice_id_threshold"]),
                                              float(self.settings["voice_trust_seconds"]))
                theirs = self.known_voice(who)
                if theirs is False:
                    return out  # someone else talking: nothing is begun for them
            if theirs and self._plain_command(text):
                return out  # done in an instant, and there's nothing to ask
            out["judge"] = self._soft_judge(text)
            if not theirs and not plainly_a_request(text) and not looks_like_answer(text):
                return out
        else:
            out["judge"] = self._start_judge(text, follow_up)
        try:
            meant, conv = self._would_mean(text)
            out["head"] = await self.brain.head_start(meant, conv, {**self._turn_ctx(s, {}), "unsure": unsure})
        except Exception:  # noqa: BLE001 - only a head start: the ordinary turn still happens
            log.debug("no head start", exc_info=True)
        return out

    async def _take_begun(self, s: Session, text: str) -> None:
        """What was begun early, if these are still the words."""
        task, s.begun = s.begun, None
        if task is None:
            return
        try:
            got = await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
        except Exception:  # noqa: BLE001
            task.add_done_callback(lambda t: None if t.cancelled() or t.exception() else drop_early(t.result()))
            return
        if got["text"] != text.strip():
            drop_early(got)
            return
        s.head, s.early_judge = got["head"], got["judge"]

    def _turn_ctx(self, s: Session, speaker: dict) -> dict:
        """What the brain is told about this turn besides the words."""
        _, hint = self._trouble_hint()
        return {"ringing": s.ringing or next((d.ringing for d in self.devices() if d.ringing), None),
                "present": self.present(), "hint": hint,
                "woken": bool(getattr(s, "woken", False)),  # this listen began with "hey buddy"
                # Who's talking: their name, or "unknown voice" when it's clearly someone Buddy doesn't know.
                "speaker": speaker.get("name") or self._same_speaker() or (
                    "unknown voice" if self.stranger(speaker) else "")}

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
            sorry = str(e) if "Update Buddy" in str(e) else "Hmm, I didn't quite get that. Say it again for me?"
            await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant",
                                     "text": sorry})
            await s.speak(sorry)
            return
        stt_ms = int((time.monotonic() - t0) * 1000)
        timing.mark("stt_done")
        conf = getattr(text, "confidence", None)  # how sure the ears were of the words (Plan S 2c)
        s.heard_conf = conf
        s.heard_unsure = getattr(text, "unsure", ())
        s.speaker = await who_task
        s.turn_audio = audio
        if silent != "remote":  # over the music the voice is muddied: don't learn from it
            await self._learn_voice(s.speaker)
        wid, s.wake_id = s.wake_id, ""
        known = self.known_voice(s.speaker)
        if silent in (None, "soft"):
            await self._take_begun(s, str(text))
        mood = self.guard.mood()
        asked = getattr(s, "asked_text", "")
        if asked and time.time() - getattr(s, "asked_at", 0) < 30 and text.strip():
            cleaned = intents.strip_echo(text, asked)  # the tail of Buddy's own question, heard back
            if intents.is_echo(cleaned, asked):
                cleaned = ""  # all of it is what Buddy just said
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
            # Stopped by "hey buddy", and all that's heard is what it was saying itself: that was its own voice.
            if s.cut_in and self.conv.interrupted and (not text.strip() or intents.is_echo(text, s.interrupted_text)):
                rest, self.conv.interrupted, s.cut_in, s.interrupted_text = self.conv.interrupted, "", False, ""
                self.record("false_cut_in", session=s.id)
                await s.speak(rest)
                return
            s.interrupted_text = ""
        # How loud it was and what came out: shows a too-quiet (or clipping) mic in the Activity tab.
        if len(audio):
            peak = float(np.abs(audio.astype(np.int32)).max())
            spelling = (self.conv.pending or {}).get("intent") == "wifi_pass"
            self.record("capture", session=s.id, heard="(hidden)" if spelling else text, speech_s=round(speech_s, 2),
                        loudest_db=round(20 * np.log10(max(peak, 1.0) / 32768), 1), **getattr(s, "echo_info", {}),
                        level_db=round(rms_dbfs(audio), 1), clipped=bool(peak >= 32000), mode=silent or "normal",
                        **({"speaker": s.speaker.get("name") or (f"{s.speaker['learning']} (still learning)"
                                                                 if s.speaker.get("learning") else "unknown"),
                            "voice_score": s.speaker.get("score")} if s.speaker else {}))
        if silent == "remote":
            # Listening over the music for a short command (Dec 2026: "stop" or "off" should just work over music).
            # Only their own voice counts, and only a music command: anything else, lyrics included, is let go.
            window = self.music_follow_window()
            command = intents.music_follow_up(text) if window else ""
            if (known and self._music_command(text)) or command:
                self.record("music_remote", session=s.id, heard=text, **({"follow_up": command} if command else {}))
                await self._accept(s, command or text, stt_ms)
                return
            if intents.wake_heard(text) and known is not False:
                # "Hey buddy, ..." that the wake word missed under the music: the words decide, as for an unsure one.
                verdict, why = self._words_verdict("unsure", text, known, mood, wid, conf)
                if verdict == "answer":
                    self.record("wake_verified", session=s.id, heard=text)
                    await s.wake_sound_once()
                    self.guard.answering("unsure")
                    await self._accept(s, text, stt_ms)
                    return
            await s.set_state("idle")
            return
        if silent and self.music.active and not intents.wake_heard(text):
            if known and self._music_command(text):
                # A voice Buddy knows saying "stop" or "off" over the music: that's the music (the singer isn't
                # someone Buddy knows, so lyrics still don't count).
                if wid:
                    self.wakes.update(wid, words=text, answered=True, known_voice=known,
                                      why="your voice, saying a music command over the music")
                await self._accept(s, text, stt_ms)
                return
            await s.set_state("idle")  # over music, only words with "hey buddy" in them count: the rest is lyrics
            return
        if silent == "soft":
            await self._soft_heard(s, text, known, stt_ms)
            return
        if silent == "unsure":
            # Plan A: an unsure "hey buddy" (a noisy room, or Buddy being careful). Only words that START with
            # "hey buddy" count; anything else, a video's sentence about trains included, is ignored.
            verdict, why = self._words_verdict("unsure", text, known, mood, wid, conf)
            if verdict != "answer" and self._always_heard(text):
                verdict, why = "answer", "it was \"stop\" or \"off\", which always works"
            self.wakes.update(wid, words=text, answered=verdict == "answer", why=why, known_voice=known)
            if verdict != "answer":
                self.record("wake_rejected", session=s.id, heard=text, how=why)
                await self.note(s, f'Heard "{text}", but {why}, so it wasn\'t for me.')
                await s.set_state("idle")
                return
            self.record("wake_verified", session=s.id, heard=text)
            await s.wake_sound_once()
            self.guard.answering("unsure")
            await self._accept(s, text, stt_ms)
            return
        if silent == "wake":
            # A soft "hey buddy" out of nowhere. If the words are clearly something else, ignore it;
            # if they're unclear, wake up anyway to be sure.
            words = text.lower().split()
            starts_buddy = not intents.about_buddy(text) and (
                intents.has_wake(text) or any(w.startswith(("budd", "bod", "bud")) for w in words[:3]))
            if not words and known:
                # Dec 2026: a voice Buddy knows, right after a "hey buddy" in a quiet room, and the words didn't come
                # through. That's them calling it quietly: make the noise and listen properly (no more trying twice).
                self.wakes.update(wid, words="", answered=True, known_voice=known,
                                  why="I couldn't make out the words, but it was your voice just after \"hey buddy\"")
                self.record("wake_verified", session=s.id, heard="(your voice, no words)")
                await self._accept(s, "", stt_ms)
                return
            if not starts_buddy:
                # Not clearly "hey buddy": stay quiet unless the words were plainly said to Buddy.
                self.judge.hear(text)
                verdict, why = self._words_verdict("wake", text, known, mood, wid, conf)
                for_buddy = verdict == "answer" or self._always_heard(text)
                if verdict == "judge" and words:
                    for_buddy = await self.judge.is_for_buddy(
                        text, True, self.conv.last_reply,
                        time.time() - self.last_spoke_at if self.last_spoke_at else 1e9)
                    why = "the words didn't sound like they were for me"
                if not for_buddy:
                    self.wakes.update(wid, words=text, answered=False, known_voice=known, why=why)
                    self.record("wake_rejected", session=s.id, heard=text, how=why)
                    await self.note(s, f'Heard "{text}", but it didn\'t sound like it was for me.')
                    await s.set_state("idle")
                    return
            verdict, why = self._words_verdict("wake", text, known, mood, wid, conf)
            if verdict == "ignore" and not self._always_heard(text):
                self.wakes.update(wid, words=text, answered=False, why=why, known_voice=known)
                self.record("wake_rejected", session=s.id, heard=text, how=why)
                await self.note(s, f'Heard "{text}", but {why}.')
                await s.set_state("idle")
                return
            e = self.wakes.get(wid) or {}
            self.wakes.update(wid, words=text, answered=True, known_voice=known,
                              why=("the words started with \"hey buddy\"" if starts_buddy else
                                   "the words sounded like they were for me") + (f" ({e['reason']})" if e.get("reason") else ""))
            self.guard.answering("wake-check")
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
            if silent == "context":
                # A clear "hey buddy" in a room that wasn't quiet. Where it came in the words says a lot: at the start
                # (or the end) it's a call; in the middle of a long sentence it's a video or people talking about Buddy.
                verdict, why = self._words_verdict("context", text, known, mood, wid, conf)
                if verdict != "judge":
                    if verdict == "ignore" and self._always_heard(text):
                        verdict, why = "answer", "it was \"stop\" or \"off\", which always works"
                    self.wakes.update(wid, words=text, answered=verdict == "answer", why=why, known_voice=known)
                    self.record("heard", session=s.id, heard=text, for_buddy=verdict == "answer", how=why,
                                stt_ms=stt_ms)
                    if verdict == "ignore":
                        await self.note(s, f'Heard "{text}", but {why}, so it wasn\'t for me.')
                        await s.set_state("idle")
                        return
                    await s.wake_sound_once()
                    self.guard.answering("context")
                    await self._accept(s, text, stt_ms)
                    return
            self.judge.hear(text)
            since = time.time() - self.last_spoke_at if self.last_spoke_at else 1e9
            for_buddy = await self.judge.is_for_buddy(text, mentioned, self.conv.last_reply, since)
            self.record("heard", session=s.id, heard=text, for_buddy=for_buddy, how=self.judge.last_how,
                        stt_ms=stt_ms)
            self.wakes.update(wid, words=text, answered=for_buddy, known_voice=known,
                              why="the words sounded like they were for me" if for_buddy else
                              "the words didn't sound like they were for me")
            if not for_buddy:
                await self.note(s, f'Heard "{text}" and decided it wasn\'t for me.')
                await s.set_state("idle")
                return
            if silent == "context" and mentioned:
                await s.wake_sound_once()  # "hey buddy" in a room that wasn't quiet: still gets its noise
            self.guard.answering("context")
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
                s.follow_up = follow_up  # still the same wait: the same rules for what counts
                return
            s.relistened = False
            if s.woken:  # the "didn't hear anything" sound only after "hey buddy", never mid-conversation
                await s.earcon("nospeech")
            await s.set_state("idle")
            return
        s.relistened = False
        sorry = await self._ask_again(s, text, known, conf, wid)
        if sorry:
            await s.speak(sorry, then_listen=True)
            return
        if self._chatter(text, follow_up):
            self.record("heard", session=s.id, heard=text, for_buddy=False, how="talk after an answer")
            self.brain.overhear(text.strip())
            await self.note(s, f'Heard "{text}" and decided it wasn\'t for me.')
            await s.set_state("idle")
            return
        if not intents.strip_wake(text):  # just "hey buddy" and a pause: wait for the question
            s.wake_id = wid  # the question that follows is still this wake's
            await s.start_listening(earcon=False, no_speech_s=6.0)
            return
        if wid and mood.manual and known is False and not self._always_heard(text):
            # "We're talking" mode: only voices Buddy knows can wake it (stop and off always work).
            why = f"a voice I don't know, and {mood.why}"
            self.wakes.update(wid, words=text, answered=False, why=why, known_voice=known)
            await self.note(s, f'Heard "{text}", but {why}.')
            await s.set_state("idle")
            return
        if self.guard.stopped_soon() and self._always_heard(text):
            # Stopped within a few seconds of an answer it chose to give: it shouldn't have answered. Be careful.
            self.guard.strike("stopped soon after answering")
            last = self.wakes.last_answered()
            if last and not last.get("label"):
                self.wakes.update(last["id"], label="not_for_buddy", auto=True)
            self.record("strike", why="stopped within a few seconds of answering")
        if wid or follow_up:
            e = self.wakes.get(wid) if wid else None
            why = (e or {}).get("reason") if e else (
                "I'd just asked you something, so I was listening for your answer" if follow_up == "question" else
                "I'd just answered you and was still listening for a reply")
            if wid:
                self.wakes.update(wid, words=text, answered=True, why=why, known_voice=known)
            else:
                self.wakes.add(kind="follow-up", decision="follow-up", words=text, answered=True, why=why,
                               known_voice=known, strict=mood.strict, mood=mood.why)
        self.guard.answering("follow-up" if follow_up else "wake")
        early, s.early_judge = s.early_judge, None
        await self.respond(s, text, stt_ms=stt_ms, judge=self._start_judge(
            text, follow_up, early, stranger=bool(wid) and self.stranger(s.speaker)))

    REDO_WITHIN_S = 180  # "No, I said Epic": the line it corrects was this recent

    def _last_turn(self) -> tuple[str, str] | None:
        """(what he said, what Buddy answered) in the last exchange, if it's recent."""
        h = self.conv.history
        if len(h) >= 2 and h[-1]["role"] == "assistant" and h[-2]["role"] == "user" \
                and time.time() - float(h[-2].get("t", 0)) < self.REDO_WITHIN_S:
            return h[-2]["content"], h[-1]["content"]
        return None

    def _would_mean(self, text: str) -> "tuple[str, object]":
        """What `_understood` will make of these words, without changing anything: the head start has to ask Claude the
        very same thing, or it's thrown away ("No, I said Austria" and every put-right word used to start again)."""
        meant = misheard.parse_correction(text)
        last = self._last_turn() if meant else None
        if meant and last:
            new, _ = misheard.redo_text(last[0], meant)
            if new:
                conv = copy.copy(self.conv)
                conv.history = self.conv.history[:-2]
                return new, conv
        fixed, _ = self.misheard.apply(text)
        return self.vocab.correct(fixed)[0], self.conv

    async def _understood(self, s: Session, text: str) -> str:
        """Plan S phase 3: what Buddy takes the words to mean. (3c) "No, I said Epic" takes the last turn back and does
        the corrected request; (3b) pairs he has corrected before are put right; (3a) a word nearly one of his own (an
        artist, a name, a subject) is swapped for it. Says what it did in the chat, so a wrong guess can be seen."""
        meant = misheard.parse_correction(text)
        last = self._last_turn() if meant else None
        if meant and last:
            new, pair = misheard.redo_text(last[0], meant)
            if new:
                if pair:
                    self.misheard.learn(*pair)
                h = self.conv.history
                del h[-2:]  # the wrong turn comes out of the conversation, so Claude isn't misled by it
                self.conv.save()
                self.record("redo", session=s.id, said=text, was=last[0], now=new, pair=list(pair) if pair else None)
                await self.note(s, f'You said "{text}", so I took "{last[0]}" back and did "{new}" instead.')
                return new
        fixed, done = self.misheard.apply(text)
        fixed, changes = self.vocab.correct(fixed)
        if fixed != text:
            self.record("vocab_fixed", session=s.id, heard=text, took=fixed, pairs=done, words=[list(c) for c in changes])
            await self.note(s, f'Heard "{text}", took it as "{fixed}".')
        return fixed

    def music_follow_window(self) -> bool:
        """Plan S 3d: for a few seconds after a song starts, "louder", "who's this by", "no, the other one" need no "hey
        buddy" and no known voice."""
        if not self.music.active:
            return False
        started = float(getattr(getattr(self.music, "state", None), "started_at", 0.0) or 0.0)
        return 0 < time.time() - started < self.MUSIC_FOLLOW_S

    MUSIC_FOLLOW_S = 8.0

    SOFT_SHORT = 3  # "Yes please", "Go on then": too short to know a voice by, so an answer to an offer counts

    async def _soft_heard(self, s: Session, text: str, known: "bool | None", stt_ms: int) -> None:
        """Words heard in the quiet moment after an answer that asked nothing (no light was on). Dec 2026: the light
        should stay off, but a reply straight back should still be heard, and a friend answering mustn't set Buddy
        off. So: only the voice Buddy was just talking to, only something said to Buddy, else silence."""
        rest = intents.strip_wake(text).strip() if intents.has_wake(text) else text.strip()
        who = (s.speaker or {}).get("name") or ""
        talking_to = self._same_speaker()
        offered = closers.offers(self.conv.last_reply)
        short_yes = len(rest.split()) <= self.SOFT_SHORT and looks_like_answer(rest) and (
            offered or (known is True and self._answers_wanted(rest)))

        if intents.has_wake(text) and known is not False:
            # "Hey buddy" while it was only staying nearby: that's a call like any other, on its own too.
            self.wakes.add(kind="soft", decision="soft", words=text, answered=True, known_voice=known,
                           why="you said \"hey buddy\" while I was still nearby")
            await s.wake_sound_once()
            self.guard.answering("follow-up")
            await self._accept(s, text, stt_ms)
            return

        def skip(why: str) -> None:
            self.wakes.add(kind="soft", decision="soft", words=text, answered=False, why=why, known_voice=known)
            self.record("heard", session=s.id, heard=text, for_buddy=False, how=why, stt_ms=stt_ms)

        if not rest:
            await s.set_state("idle")
            await s.stay_nearby()
            return
        if s.nearby and known is not True:
            skip("I was only nearby, and it wasn't a voice I was sure of")
            await s.set_state("idle")
            await s.stay_nearby()  # (the TV, or someone else: still here for the one I was talking to)
            return
        if not short_yes and (known is False or (who and talking_to and who != talking_to)):
            skip("a different voice answered, not the person I was talking to")
            await self.note(s, f'Heard "{text}", but it was a different voice, so it was for someone else.')
            await s.set_state("idle")
            await s.stay_nearby()  # one line from the TV doesn't end his conversation
            return
        if not short_yes and known is not True and self._chatter(text, "after"):
            skip("it sounded like talk in the room")
            self.brain.overhear(text)
            await self.note(s, f'Heard "{text}" and decided it wasn\'t for me.')
            await s.set_state("idle")
            return
        judge = None
        if not (short_yes or intents.has_wake(text) or (known is True and self._plain_command(rest))):
            # Checked while the answer is being worked out, not before (22 Dec 2026: waiting for this first was 1 to 1.7 s
            # of nothing on every line of a conversation). Until it says yes: no light, no sound, and nothing is done.
            judge, s.early_judge = s.early_judge or self._soft_judge(text), None
        lit = asyncio.create_task(self._light_when_sure(s, judge))
        try:
            await self.respond(s, text, stt_ms=stt_ms, judge=judge)
        finally:
            lit.cancel()
        if said_no(judge):
            s.soft_from = 0.0  # talking to someone else now: leave them to it
            self.wakes.add(kind="soft", decision="soft", words=text, answered=False, known_voice=known,
                           why="it didn't sound like it was for me")
            return
        self.wakes.add(kind="soft", decision="soft", words=text, answered=True, known_voice=known,
                       why="you carried on talking to me just after my answer")

    def _plain_command(self, text: str) -> bool:
        """"Bit quieter", "how long is left?", "cancel that": word for word something Buddy does by itself. In the voice
        it's talking to there's nobody else it could be for, so it isn't asked about first (that took 0.9 s)."""
        text = intents.fix_heard(intents.strip_wake(text).strip())
        found = intents.match(text, self.brain.now())
        return bool(found) and intents.instant(found.name, text)

    def _soft_judge(self, text: str) -> asyncio.Task:
        """"Was that for me?", for words said just after an answer. Can't tell: yes to a plain request or to an answer
        to its offer, no to the rest."""
        self.judge.hear(text)
        rest = intents.strip_wake(text).strip()
        offered = closers.offers(self.conv.last_reply)

        async def check() -> bool:
            # Two asked at once (22 Dec 2026). Haiku's yes is quick and right, so it lets the answer out; its no is not
            # (it turned away 5 of 32 real lines), so a no is only ever Sonnet's.
            careful = asyncio.create_task(self.judge.addressed(text, self.conv.last_reply, 0))
            try:
                if await self.judge.addressed(text, self.conv.last_reply, 0, quick=True) is True:
                    careful.cancel()
                    return True
                verdict = await careful
            except asyncio.CancelledError:
                careful.cancel()
                raise
            return verdict is True or (verdict is None and (plainly_a_request(rest) or
                                                            (offered and looks_like_answer(rest))))
        return asyncio.create_task(check())

    async def _light_when_sure(self, s: Session, judge: "asyncio.Task | None") -> None:
        """The thinking light, as soon as it's known that the words were for Buddy."""
        if judge is not None:
            await asyncio.wait({judge}, timeout=4.0)
            if said_no(judge):
                return
        self.set_awake(True)
        self.guard.answering("follow-up")
        if s.state == "thinking":
            await s.set_state("thinking", force=True)  # (it already was, quietly: the light has to be told)

    async def _mac_video_loop(self) -> None:
        """Every 15 s: is the Mac playing a video? Then Buddy is careful, as when the room sounds like the TV."""
        from . import macmedia
        while True:
            try:
                await asyncio.sleep(15)
                if self.settings["mac_video_check"]:
                    video, call = await macmedia.busy_with()
                    what = video or call
                    if what and self.guard.mac_video_until <= time.time():
                        log.info("the Mac is %s (%s): being careful", "playing a video" if video else "in a call", what)
                    self.guard.mac_video(what, call=not video)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a failed check just means no change
                log.debug("mac video check failed", exc_info=True)

    # ---------- Plan S 2d: one "for Buddy?" decision, with all the clues ----------
    SURE_TTL_S = 300.0

    def sure_at(self) -> float:
        """How high a wake score counts as a clear "hey buddy": the setting, nudged (at most 8 points) by the wakes Wells
        has labelled on /wakes once there are enough of them."""
        base = float(self.settings.get("wake_sure_threshold", 0.8))
        now = time.monotonic()
        cached = getattr(self, "_sure_cache", None)
        if cached is None or now - cached[0] > self.SURE_TTL_S or cached[2] != base:
            try:
                tuned = forbuddy.tuned_sure_at(self.wakes.labelled(), base)
            except Exception:  # noqa: BLE001 - a bad log line mustn't stop Buddy hearing
                tuned = base
            if tuned != base:
                log.info("the wake threshold is %.2f (set %.2f), tuned from the labelled wakes", tuned, base)
            self._sure_cache = cached = (now, tuned, base)
        return cached[1]

    def clues(self, score: float | None = None, quiet: bool | None = None, voice: "bool | None" = None,
              confidence: float | None = None) -> "forbuddy.Clues":
        """Everything known right now about whether a line is for Buddy (see forbuddy.py)."""
        last = (self.conv.last_reply or "").rstrip()
        on = bool(self.music.active)
        db = getattr(getattr(self.music, "state", None), "level_db", None) if on else None
        return forbuddy.Clues(score=score, quiet=quiet, music=on, music_db=None if db is None else round(db, 1),
                              voice=voice, confidence=None if confidence is None else round(confidence, 2),
                              buddy_spoke_s=(time.time() - self.last_spoke_at) if self.last_spoke_at else None,
                              asked=last.endswith("?") and time.time() - self.conv.last_active < 30)

    def _words_verdict(self, kind: str, text: str, known: "bool | None", mood, wid: str,
                       conf: float | None) -> tuple[str, str]:
        e = self.wakes.get(wid) if wid else None
        d = forbuddy.decide_words(kind, text, self.clues(score=(e or {}).get("score"), quiet=(e or {}).get("quiet"),
                                                         voice=known, confidence=conf), mood)
        if wid:
            self.wakes.update(wid, clues=d.clues)
        return d.verdict, d.reason

    ASK_AGAIN_EVERY_S = 20.0

    async def _ask_again(self, s: Session, text: str, known, conf: float | None, wid: str) -> str:
        """The ears weren't sure of the words (Plan S 2c). Returns what to say ("Sorry, the music was loud. Say that
        again?"; the caller says it, as the answer to this line), or "" when the words are good enough."""
        if conf is None or not intents.strip_wake(text) or self._always_heard(text):
            return ""
        if time.time() - getattr(s, "asked_again_at", 0.0) < self.ASK_AGAIN_EVERY_S:
            return ""  # it already asked: work with what it has
        c = self.clues(voice=known, confidence=conf)
        if not forbuddy.ask_again(c, intents.strip_wake(text)):
            return ""
        s.asked_again_at = time.time()
        s.duck_until = time.monotonic() + WAKE_HOLD_S
        why = f"the ears were only {int(conf * 100)}% sure of \"{text}\"" + (", with music playing" if c.music else "")
        self.record("asked_again", session=s.id, heard=text, confidence=round(conf, 2), music=c.music)
        if wid:
            self.wakes.update(wid, words=text, answered=False, why=why + ", so I asked for it again",
                              known_voice=known, clues=c.as_dict())
        await self.note(s, f'Heard "{text}" but {why}, so I asked you to say it again.')
        return forbuddy.sorry_line(c)

    def _music_command(self, text: str) -> bool:
        """A short thing for the music, said while it plays: stop, off, pause, next, back, louder, quieter."""
        rest = intents.strip_wake(text or "").strip()
        if not rest or len(rest.split()) > 8:
            return False
        if intents.halts_music(rest) or intents.wants_off(rest) or intents.stops_music(rest):
            return True
        it = intents.match(rest, self.brain.now())
        return bool(it and (it.name in ("off", "stop", "volume") or
                            (it.name == "music" and it.args.get("action") in
                             ("pause", "next", "previous", "seek", "shuffle", "favourite"))))

    def _always_heard(self, text: str) -> bool:
        """"Stop", "off", "snooze": these always work, whatever mood Buddy is in."""
        rest = intents.strip_wake(text or "").strip()
        if not rest:
            return False
        if intents.wants_off(rest):
            return True
        it = intents.match(rest, self.brain.now())
        return bool(it and it.name in ("off", "stop", "snooze"))

    def _listen_after(self, reply: Reply) -> "bool | str":
        """Keep the mic open after this answer? True: the light stays on (it asked something). "soft": no light,
        a few seconds of quiet listening for the same voice (it didn't ask, but you might carry on). False: no.
        Plan A: when Buddy is being careful (company, a video, "we're talking" mode, a strike) only after it actually
        asked something, and never softly."""
        strict = self.guard.mood().strict
        if not reply.follow_up:
            return "soft" if (reply.soft and not strict) else False
        if strict and not (reply.text or "").rstrip().endswith("?") and not self.conv.cooking:
            return False
        return True

    JUDGE_MIN_WORDS = 7  # after "hey buddy": shorter than this is plainly for Buddy ("what's the weather")

    def _chatter(self, text: str, follow_up: str) -> bool:
        """A short remark while Buddy waited after an answer (no "hey buddy", and it hadn't asked anything) that isn't
        a command, a question or a correction: that's the room talking, dropped without going to Claude at all.
        Longer lines are checked with Claude, which stays quiet if unsure. (Dec 2026: it answered an hour of family
        talk, each answer reopening the mic.)"""
        if follow_up != "after" or self.conv.pending or intents.has_wake(text):
            return False
        rest = text.strip()
        if self._answers_wanted(rest):
            return False
        if (not rest or len(rest.split()) >= self.JUDGE_MIN_WORDS or intents.is_off(rest)
                or intents.match(rest, self.brain.now()) is not None):
            return False
        return not (plainly_a_request(rest) or (rest.endswith("?") and len(rest.split()) <= 8)
                    or (_CORRECTING.match(rest) and len(rest.split()) >= 2))

    def _answers_wanted(self, rest: str) -> bool:
        """The missing bit of something they asked for ("Quarter past seven", with an alarm still waiting for its time)."""
        return bool(self.brain.wanted.context()) and len(rest.split()) < self.JUDGE_MIN_WORDS and looks_like_answer(rest)

    def _start_judge(self, text: str, follow_up: bool, early: "asyncio.Task | None" = None,
                     stranger: bool = False) -> "asyncio.Task | None":
        """Was this said to Buddy, or to someone else? Checked (by Sonnet) at the same time as the answer is worked
        out, so it costs no extra wait; the answer is dropped if it wasn't. Dec 2026: "Hey buddy. Oh my god, you went
        to Barcelona?" (to a friend) got answered, and "maybe a bit less, like..." (to Buddy) got ignored."""
        if self.conv.pending:
            return None  # Buddy or a job is waiting on an answer: that's always for it (the LTA username)
        rest = intents.strip_wake(text).strip()
        if not rest or intents.is_off(rest):
            return None
        if follow_up and not intents.has_wake(text):
            asked = self.conv.last_reply.rstrip().endswith("?")
            if (asked and looks_like_answer(rest)) or self._answers_wanted(rest):
                return None  # plainly the answer to its question ("Yes.", "Half seven.")
            if intents.match(rest, self.brain.now()):
                return None  # "turn it up", "what's the weather": something Buddy does, so don't wait
            # Anything else is checked too: Dec 2026, after "What time should I set it for?", "Okay. I know" and
            # "What's up?" (said to their mum) both got answered.
        elif stranger and not intents.has_wake(text) and not plainly_a_request(rest):
            pass  # a few words in a voice it doesn't know, with no "hey buddy" in them: checked, whatever the length
        elif not intents.about_buddy(text) and (len(rest.split()) < self.JUDGE_MIN_WORDS or plainly_a_request(rest)
                                                or (not follow_up and ends_asking(rest))):
            return None  # "hey buddy" and then a question or an instruction: that's for Buddy
        if early is not None:
            return early  # already asked, on the same words
        self.judge.hear(text)
        since = 0 if follow_up else (time.time() - self.last_spoke_at if self.last_spoke_at else 1e9)
        quiet_if_unsure = stranger or intents.about_buddy(text) or (
            follow_up and not intents.has_wake(text) and not self.conv.last_reply.rstrip().endswith("?"))

        async def check() -> "bool | None":
            # (Sonnet alone: a quick yes from Haiku has only been checked on follow-ups, not on "hey buddy" said to a friend)
            verdict = await self.judge.addressed(text, self.conv.last_reply, since)
            return False if verdict is None and quiet_if_unsure else verdict
        return asyncio.create_task(check())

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
        await s.set_state("thinking", force=True)  # (it already was, quietly: the light has to be told)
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
        if getattr(s, "turn_notes", None) is not None:
            s.turn_notes.append(text)  # (the black box shows what Buddy quietly changed on the way)
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "note", "text": text})

    async def online_say(self, text: str, listen: bool = False) -> None:
        """The online job speaking up: a question for you, or how it went."""
        for _ in range(3):
            targets = self.devices() or [x for x in self.sessions.values() if x.role == "ui"]
            if not targets:
                return
            said = await self.announce(
                targets[0], text, "(said while doing a job online)", listen=listen, give_up_s=A_DAY_S,
                awake_only=True, pending={"intent": "online_answer"} if listen else None)
            if said or targets[0].id in self.sessions:
                return
            await asyncio.sleep(self.RECONNECTS_WITHIN_S)  # the desk unit dropped off before it was said: ask when it's back

    RECONNECTS_WITHIN_S = 10

    def nudge(self, line: str, pending: dict) -> None:
        """"I've got something to tell you": once the answer's been said and it's gone quiet for a moment."""
        targets = self.devices() or [x for x in self.sessions.values() if x.role == "ui"]
        if targets:
            self._soon(self.announce(targets[0], line, "(you have homework news waiting: say it if they ask)",
                                     listen=True, pending=pending, give_up_s=120, awake_only=True, quiet_s=1.0))

    async def _offer_interrupted_jobs(self) -> None:
        """A restart cut a job off: it was paused, and Buddy offers to carry on once someone can hear it."""
        await asyncio.sleep(20)
        for j in self.brain.board.jobs.values():
            if j["status"] == "paused" and j.get("note") == "interrupted by a restart":
                await self.say_later(f"I was in the middle of {j['goal']} when I restarted. "
                                     "Say carry on with the job to finish it.", False)
        try:
            back = self.brain.coder.after_restart()   # a change to Buddy's own code just went live (or was put back)
        except Exception:  # noqa: BLE001 - never stop start-up for this
            log.exception("checking a self-install failed")
            back = ""
        if back:
            await self.say_later(back, False)

    async def say_later(self, text: str, listen: bool = False) -> None:
        """A background job (sci-fi mode) is done: said when there's a gap."""
        targets = self.devices() or [x for x in self.sessions.values() if x.role == "ui"]
        if targets:
            await self.announce(targets[0], text, "(a job I did in the background)", listen=listen,
                                give_up_s=A_DAY_S, awake_only=True, missed="what you asked me to work on")

    async def online_checkin(self, job) -> None:
        """A web job has been going two minutes. Say so and ask; the job is NOT paused and carries on whatever
        the answer (or no answer), unless they say stop."""
        targets = self.devices() or [x for x in self.sessions.values() if x.role == "ui"]
        if not targets:
            return
        line = (f"I'm still working on this one: {job.short().rstrip('.')}. Do you want me to keep going, or do you "
                "want to take a look? Say stop the task to cancel it.")
        await self.announce(
            targets[0], line, "(said while still doing the job online; it carries on meanwhile)", listen=True,
            pending={"intent": "online_checkin", "job": job.id}, awake_only=True,
            # Finished by the time there's a gap, or asking something itself? Then there's nothing to add.
            ready=lambda: {} if job.status == "working" else None)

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
                if now.hour >= 5 and self.ainews.state.get("day") != today:
                    await self.ainews.refresh()  # free public lists, once a day
                await self.check_mic_alive()
                self.night_check()
                if now.hour >= 7:
                    await self.deliver_selfcheck()
                if now.hour >= 19:
                    await self.deliver_evening_moment()
                if (now.hour, now.minute) >= (18, 30) and self.ainews.pending(today):
                    await self.deliver_ai_news()  # not said this morning: the evening moment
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
        homework.save(self.settings.data_dir, result)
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
        key = re.sub(r"\W+", " ", (job.result or "").lower())[:120]
        words: dict | None = None  # how to put it: decided once, when the moment comes

        def ready() -> dict | None:
            nonlocal words
            if words is None:
                if key and key in self.reported:
                    return None  # already told them this (a second job that found the same thing)
                self.reported = (self.reported + [key])[-20:]
                words = self._report_words(job)
            return words
        # Told "off"? It keeps the result until they say "hey buddy" again.
        await self.announce(s, "", ready=ready, quiet_s=4, awake_only=True, give_up_s=A_DAY_S,
                            missed=f"how {job.topic or 'a job online'} went: {(job.result or '')[:300]}")

    def _report_words(self, job) -> dict:
        """How to say that a job online has finished."""
        what = job.topic or "that"
        moved_on = self.last_user_at > job.started + 5  # they've talked about other things since asking
        if job.status != "done":
            why = (job.result or "").strip().rstrip(".")
            line = f"I couldn't manage {what}" + (f": {why[:140]}." if why and len(why) < 160 else ".")
            return {"text": line, "note": "(the online job failed; told them once, nothing more to say about it)"}
        if not moved_on and job.result:
            # They asked, and nothing else has come up since: just tell them.
            return {"text": job.result, "listen": True,
                    "note": "(the online job I was doing finished; I told them the result)"}
        return {"text": f"By the way, I've got {what}. Want to hear it?", "listen": True,
                "note": "(the online job finished; offering the result)",
                "pending": {"intent": "online_report", "text": job.result}}

    async def play_user_sound(self, s: Session, name: str) -> None:
        if name == "reminder":
            await self._play_reminder_sound(s, await asyncio.to_thread(self.sounds.own, name))
            return
        pcm = user_sound(self.settings.data_dir, name)
        if pcm and self.settings["sound_effects"]:
            await s.play_sound(pcm)
            await asyncio.sleep(len(pcm) / BYTES_PER_S)  # let it finish before Buddy speaks

    async def _play_reminder_sound(self, s: Session, pcm: bytes) -> None:
        """Your reminder sound, twice, properly loud (reminder_volume) even if Buddy is turned down; then the volume goes
        back, so the voice after it is as quiet as you left it. No sound of yours: the desk unit's own chime."""
        if not pcm:
            await s.earcon("chime")
            await asyncio.sleep(1.6)
            return
        level, loud = self.brain.volume, max(self.brain.volume, clamp(self.settings["reminder_volume"]))
        if loud != level:
            await s.send_json({"type": "volume", "level": loud})
        try:
            await s.play_sound(pcm + b"\0" * (BYTES_PER_S // 4 * 2) + pcm)
            await asyncio.sleep(2 * len(pcm) / BYTES_PER_S + 0.7)
        finally:
            if loud != level:
                await s.send_json({"type": "volume", "level": self.brain.volume})

    SENT_CHECKS = (4, 6, 10, 20)  # seconds between looks at how a text got on

    async def _check_sent(self, s: Session, name: str, phone: str, since: float, sid: str = "") -> None:
        """A few seconds after a text: if it failed, say so, and why (Buddy's phone line knows; Dec 2026)."""
        if not sid:
            return
        for wait in self.SENT_CHECKS:
            await asyncio.sleep(wait)
            ok, why = await self.line.result(sid)
            if ok is False:
                await self.announce(s, f"That message to {name} didn't get through: {why}.",
                                    missed=f"a text to {name} that didn't get through: {why}")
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
                if not self.settings["texting_on"] or not self.line.ready() or not self.contacts.list():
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
                        self._soon(self.announce(
                            s, f"You've got a message from {c.name}.", sound="message_received",
                            missed=f"a text from {c.name}", note=(
                                f'(A text from {c.name} just arrived: "{m["text"][:400]}". I only said who '
                                "it's from. If they ask what it says, read it out.)")))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - never let this loop die
                log.exception("inbox loop")

    async def _mail_loop(self) -> None:
        """Your Gmail, read only: tell you (once) when mail arrives from Vinted, Claude or whoever you watch."""
        while True:
            try:
                await asyncio.sleep(120)
                if not self.awake or not self.inbox.watching():
                    continue                    # not looked at while asleep: it'll be said when Buddy wakes
                new = await self.inbox.poll()
                s = next(iter(self.devices()), None) or next(iter(self.sessions.values()), None)
                text = spoken_new(new)
                if text and s is not None:
                    self._soon(self.announce(s, text, note="(This was a new-email heads-up, said on my own. I only read "
                                             "the sender and subject, never the message.)", missed=text))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - never let this loop die
                log.exception("mail loop")

    async def announce(self, s: Session, text: str, note: str = "", **how) -> bool:
        """Say something that isn't a reply to what was just said: it waits its turn (floor.py has the rules, and the
        options: urgent, listen, missed...). It goes in the chat and the conversation too, so "what were you saying?"
        afterwards gets it again, not "I wasn't saying anything". False if it wasn't said after all."""
        return await s.floor.say(text, note=note or "(I said this on my own, not as an answer. If they ask what I was "
                                 "saying, or missed it, say it again.)", **how)

    async def respond(self, s: Session, text: str, stt_ms: int = 0, judge: "asyncio.Task | None" = None) -> None:
        if len(text.split()) > 4:  # "okay thanks" isn't moving on to something else
            self.last_user_at = time.time()
        s.turn_running += 1
        timer = timing.current.get()
        if timer:
            timer.text = text
        try:
            await self._respond(s, text, stt_ms, judge)
        except asyncio.CancelledError:  # stopped before it was done: what he asked for isn't forgotten
            self.brain.wanted.cut_off(text, set((getattr(s, "turn_ctx", None) or {}).get("tools", [])))
            raise
        finally:
            if judge is not None and not judge.done():
                judge.cancel()
            s.turn_running -= 1
            if getattr(s, "tell_missed", False):  # their task is done: now what they missed
                s.tell_missed = False
                self._soon(self.reminders.tell(s))
            want, s.come_back = getattr(s, "come_back", None), None
            if want is not None:  # they were sidetracked: back to what they wanted
                self._soon(self._come_back(s, want))
            self.finish_timing(timer)  # if Buddy didn't speak (it's already done if it did)

    async def _come_back(self, s: Session, want) -> None:
        """"Now, that alarm. What time?", straight after the answer to whatever came up in between."""
        said = []

        def still():
            if not self.brain.wanted.still(want):
                return None  # done or dropped meanwhile
            said[:] = said or [self.brain.wanted.line(want)]  # (asked for again if someone spoke first: the same words)
            text = said[0]
            self.record("came_back", session=s.id, wanted=want.said, said=text)
            return {"text": text, "pending": want.pending or ({"intent": "wanted", "text": want.said} if not want.asked else None)}
        await self.announce(s, want.asked or want.said, note="(I came back to this by myself: it's what they asked for before, and it "
                            "isn't done yet.)", listen=True, ready=still, quiet_s=0.3, give_up_s=45, awake_only=True)

    async def _waiting_cues(self, s: Session, work: "asyncio.Task", speech, ctx: dict,
                            judge: "asyncio.Task | None" = None) -> None:
        """While the answer isn't ready: a soft tick after ACK_AFTER_S ("heard you"), then a quiet hum, until it is ready or
        Buddy starts to speak. A quick answer gets none of it."""
        if s.cue_pcm("got_it") == b"":
            return

        def waiting() -> bool:
            return not work.done() and not (speech and speech.started) and not ctx.get("said_while") \
                and s.state == "thinking"
        await asyncio.wait({work}, timeout=ACK_AFTER_S)
        if judge is not None:
            await asyncio.wait({judge}, timeout=4.0)
        if not waiting() or said_no(judge):
            return
        await s.cue("got_it")
        await asyncio.wait({work}, timeout=max(0.0, HUM_AFTER_S - ACK_AFTER_S))
        while waiting():
            await s.cue("thinking")
            await asyncio.wait({work}, timeout=HUM_EVERY_S)

    def finish_timing(self, timer: "timing.TurnTimer | None") -> None:
        if not timer:
            return
        row = timer.finish(self.settings.data_dir, self.record) if self.settings["timing_log"] else None
        turn_id = timer.info.get("turn_id")
        if turn_id:
            self.turns.attach_steps(turn_id, row or timer.stages())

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
        text = await self._understood(s, text)
        if ASKS.match(intents.strip_wake(text)):
            heard = await self._heard_before(s)
            if not heard:
                await s.speak("I didn't catch it, sorry. Say it again?", then_listen=True)
                return
            await self.note(s, f'You asked if I heard that. I did: "{heard}"')
            text = heard
        starting = not self.conv.history or time.time() - self.conv.last_active > CONVERSATION_IDLE_S
        hint_kind, _ = self._trouble_hint()
        ctx = s.turn_ctx = {**self._turn_ctx(s, speaker), "say": s.interim, "unsure": s.heard_unsure}
        s.heard_unsure = ()
        if judge is not None:
            ctx["for_me"] = judge  # thinking goes ahead; doing anything waits for this (brain._mine)
        if s.head is not None:
            ctx["head"], s.head = s.head, None
        speech, speaking = None, None
        if self._can_stream(s, starting, speaker):
            # Speak Claude's answer while it's being written (speech.py). Still being checked? Get it ready, but
            # don't say it until that's clear.
            speech = SpeechStream(self, timing.current.get(), live=await s.take_live(), allowed=judge)
            speech.heard = text
            if LONG_ASK.search(text):
                speech.cap = 0  # they asked for it at length: don't cut it short
            name = speaker.get("name", "")
            if (starting and name and self.settings["greet_by_voice"]
                    and time.time() - self.greeted.get(name, 0) > 3600):
                self.greeted[name] = time.time()
                speech.add_text(random.choice([f"Hey {name}!", f"Hi {name}!", f"Alright {name}?"]))
            ctx["on_text"] = speech.feed
            ctx["speech"] = speech  # (so a sentence claiming it did something waits until it really has)
            speaking = asyncio.create_task(s.speak_stream(speech))
        work = asyncio.create_task(self.brain.handle(text, self.conv, ctx))
        s.reply_task = work
        cues = asyncio.create_task(self._waiting_cues(s, work, speech, ctx, judge))
        try:
            # Only a properly long wait gets a "one sec" (see STILL_WORKING_AFTER_S).
            done, _ = await asyncio.wait({work}, timeout=STILL_WORKING_AFTER_S)
            if (not done and not ctx.get("said_while") and not (speech and speech.started)
                    and (judge is None or judge.done() and not said_no(judge))):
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
        cues.cancel()
        if ctx.get("head") is not None:
            ctx.pop("head").drop()  # begun early, but a quick rule answered it
        if reply.intent in ("error", "llm_error"):
            await s.cue("error")  # the falling pair, then the apology (a no-op until a sound set is chosen)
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
                if reply.intent != "not_for_you":  # (then it never went into the conversation)
                    self._undo_turn(text, reply)
                    self.brain.wanted.undo()
                said = intents.strip_wake(text).strip() or text
                again = any(time.time() - t < ASK_IF_FOR_ME_WITHIN_S for t, _ in self.brain.overheard)
                self.brain.overhear(said)
                if again and intents.has_wake(text) and time.time() - self.asked_for_me_at > 180:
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
                last = self.wakes.last_answered()
                if last and (last.get("words") or "") == text:
                    # Dropped, so not answered after all: the /wakes counts (misses, false answers) must say so.
                    self.wakes.update(last["id"], answered=False, why="checked alongside the answer: not for me")
                await self.note(s, f'Heard "{text}" and decided it wasn\'t for me.')
                await s.set_state("idle")
                return
        self.reminders.talked()
        if ASKED.search(text) and reply.intent.startswith("llm"):
            self.brain.clear_missed()  # they asked, and Claude had the list in front of it: don't say it twice
        if ctx.get("speaker") != "unknown voice" and not self.music.active and not s.ringing and not self.conv.cooking and not ctx.get("music_act"):
            s.come_back = self.brain.wanted.due(text, reply.text, reply.intent)
        s.tell_missed = bool(self.brain.missed) and reply.intent not in QUIET_INTENTS and not reply.follow_up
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
        if reply.keep and reply.text:
            self.tts.record_once(reply.text)
            if speech is not None and not reply.streamed:
                # The live voice charges every time: a recording is said the ordinary way, which saves it.
                speaking.cancel()
                s.stop_stream(speech)
                speech = None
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
        if starting and reply.text and not reply.keep and reply.intent not in QUIET_INTENTS and self.settings["greet_by_voice"]:
            self._greet(reply, speaker, audio)
        secret = reply.intent == "wifi_pass"  # Wi-Fi password spelling: not shown or logged
        self.record("turn", session=s.id, heard="(hidden)" if secret else text,
                    said="(hidden)" if secret else reply.text, intent=reply.intent, model=reply.model,
                    stt_ms=stt_ms, brain_ms=reply.ms)
        if reply.intent != "empty":
            row = self.turns.add(session=s.id, heard=text, said=reply.text, intent=reply.intent, model=reply.model,
                                 conf=getattr(s, "heard_conf", None), speaker=(speaker or {}).get("name", ""),
                                 tools=list(ctx.get("tools", [])), searched=list(ctx.get("searched", [])),
                                 notes=list(getattr(s, "turn_notes", []) or []), hidden=secret, stt_ms=stt_ms,
                                 brain_ms=reply.ms, echo_db=getattr(s, "echo_info", {}).get("echo_db"))
            timer = timing.current.get()
            if timer:
                timer.info["turn_id"] = row["id"]
        s.turn_notes = []
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant",
                                 "text": "(talking about the Wi-Fi password)" if secret else reply.text,
                                 "model": reply.model, "intent": reply.intent})
        if reply.text:
            slower = tts.SPEED_FACTOR.set(tts.SLOWER) if reply.slower else None  # "say that slower": this reply only
            try:
                await s.speak(reply.text, then_listen=self._listen_after(reply))
            finally:
                if slower is not None:
                    tts.SPEED_FACTOR.reset(slower)
        else:
            if reply.intent in ("off", "stop"):
                await self.note(s, f'Went quiet: I took "{text}" as {"off" if reply.intent == "off" else "stop"}.')
            elif reply.intent not in ("music", "introduce_v2"):
                await self.note(s, f'Heard "{text}" but had nothing to say back.')
            await s.set_state("idle")
        if reply.intent == "introduce_v2":
            await self.play_launch(s)  # the answer to "introduce v2" is the recording, played right here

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
        await self.announce(s, text, listen=text.endswith("?"))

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
        """Stream this answer? Not when it has to be held back: a new voice is asked "who's this?" first, or an alarm
        is going."""
        if (not self.settings["stream_replies"] or self.settings.get("speak_mode", "whole") == "whole"
                or s.ringing or s.paused is not None):
            return False
        unknown = self.stranger(speaker)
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
        follow = self._listen_after(reply)
        speech.then_listen = follow if check is None else False
        speech.end()
        said = speech.text or reply.text
        secret = reply.intent == "wifi_pass"  # Wi-Fi password spelling: not shown or logged
        self.record("turn", session=s.id, heard="(hidden)" if secret else text, said="(hidden)" if secret else said,
                    intent=reply.intent, model=reply.model, stt_ms=stt_ms, brain_ms=reply.ms, streamed=reply.streamed)
        await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant",
                                 "text": "(talking about the Wi-Fi password)" if secret else said,
                                 "model": reply.model, "intent": reply.intent})
        if reply.intent != "empty":  # the black box (/turns): streamed answers are most of what Buddy says
            row = self.turns.add(session=s.id, heard=text, said=said, intent=reply.intent, model=reply.model,
                                 conf=getattr(s, "heard_conf", None), tools=list(ctx.get("tools", [])),
                                 searched=list(ctx.get("searched", [])), notes=list(getattr(s, "turn_notes", []) or []),
                                 hidden=secret, stt_ms=stt_ms, brain_ms=reply.ms,
                                 echo_db=getattr(s, "echo_info", {}).get("echo_db"))
            timer = timing.current.get()
            if timer:
                timer.info["turn_id"] = row["id"]
        s.turn_notes = []
        await speaking
        self._after_streamed(speech, reply)
        if not speech.n_sentences:
            if reply.intent in ("off", "stop"):
                await self.note(s, f'Went quiet: I took "{text}" as {"off" if reply.intent == "off" else "stop"}.')
            elif reply.intent not in ("music", "introduce_v2"):
                await self.note(s, f'Heard "{text}" but had nothing to say back.')
            await s.set_state("idle")
        if reply.intent == "introduce_v2":
            await self.play_launch(s)  # (the streamed path used to skip this: the opening never played, 21 Dec 2026)
        if check is not None:
            try:
                fix = await check
            except Exception:  # noqa: BLE001 - a failed check mustn't break anything
                log.exception("fact-check after speaking failed")
                fix = None
            if fix:
                self.record("corrected", heard=text, said=fix.text)
                if s.state != "idle":  # they've started saying something else: it can wait
                    self._soon(self.announce(s, fix.text, "(putting right my last answer)", give_up_s=60))
                    return
                await self.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id,
                                         "role": "assistant", "text": fix.text, "intent": "correction"})
                await s.speak(fix.text, then_listen=False)
            elif follow == "soft" and s.hands_free and s.state == "idle":
                await s.listen_softly()
            elif follow and s.hands_free and s.state == "idle":
                await s.start_listening(earcon=False, no_speech_s=5.0)
                # (22 Dec 2026: always "after", so "Quarter past seven" to "What time?" was dropped as the room talking)
                s.follow_up = "question" if (speech.text or reply.text or "").rstrip().endswith("?") else "after"

    def _after_streamed(self, speech, reply: Reply) -> None:
        """What was actually said: "say that again" replays the same sound for free, and an answer that was cut
        short is kept for "carry on"."""
        if speech.rest:
            self.conv.interrupted = speech.rest
            self.conv.last_reply = speech.text  # "say that again" repeats what was heard
            self.record("answer_cut_short", said_chars=len(speech.text), kept_chars=len(speech.rest))
        if speech.live_on and speech.audio and getattr(self, "tts", None) is not None:
            for words in {speech.text, reply.text}:
                if words:
                    self.tts.remember(words, bytes(speech.audio))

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
        if self.stranger(speaker) and audio is not None:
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
            if self.music is not None and getattr(self.music, "stoppable", self.music.active):
                self.music.pause()  # "off" means off: the music stops too (it can be resumed by asking)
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
        elif kind == "alarm_sounds_preview":
            self._soon(self.preview_alarm_sounds(s, act.get("alarm", "")))
        elif kind == "alarm_stop":
            targets = [x for x in self.sessions.values() if x.ringing] or self.devices()
            for x in targets:
                await x.send_json({"type": "alarm_stop", "quiet": act.get("quiet", False)})
                x.ringing = None

    # ---------- alarms ----------
    PREVIEW_S = 3.0  # how much of each alarm sound is played when choosing

    async def preview_alarm_sounds(self, s: Session, alarm_id: str = "") -> None:
        """"Play me the alarm sounds": "Sound one", three seconds of it, "Sound two"... then which one? Each part waits for
        the one before (and for anything Buddy was saying), so nothing talks over anything."""
        names = self.sounds.names()
        words = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
        for n in range(1, min(len(names), 9) + 1):
            pcm = await asyncio.to_thread(self.sounds.pcm, n)
            if not pcm:
                continue
            if not await self.announce(s, f"Sound {words[n - 1]}.", awake_only=False):
                return
            clip = pcm[: int(self.PREVIEW_S * BYTES_PER_S)]
            await s.play_sound(clip)
            await asyncio.sleep(len(clip) / BYTES_PER_S + 0.3)
        await self.announce(s, "Which one do you want?", listen=True, pending={"intent": "alarm_sound", "id": alarm_id})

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
        if kind == "reminder":  # (the desk unit's late copy: the Mac was busy or has only just come back)
            self.reminders.begin(s, a or Alarm(id=alarm_id or "?", kind="reminder"))
        else:
            await self._let_speech_finish(s)  # a timer or alarm never cuts Buddy off mid-sentence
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

    ALARM_WAIT_S = 45.0  # the longest an alarm waits for Buddy to finish a sentence

    async def _let_speech_finish(self, s: Session) -> None:
        """An alarm or timer is due while Buddy is talking: wait for the end of what it is saying (never longer than
        ALARM_WAIT_S, and never during a phone call, where the board beeps over it as before)."""
        end = time.monotonic() + self.ALARM_WAIT_S
        while s.call is None and (s.state == "speaking" or s.floor.saying) and time.monotonic() < end:
            await asyncio.sleep(0.2)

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
        if s.call is not None:
            return False  # a phone call carries on (the board still beeps); a reminder is said when it's over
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
            if s.floor.doing() == "idle" and not s.floor.urgent_waiting():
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
        await self.announce(s, text, "(carrying on after an alarm or a reminder)", urgent=True, listen=follow_up)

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
            await self.announce(s, line, urgent=True)

    async def alarm_stopped(self, s: Session, alarm_id: str | None, reason: str) -> None:
        a = self._resolve(alarm_id)
        s.ringing = None
        s.reset_ring_ears()
        now = datetime.now(ZoneInfo(self.settings["timezone"]))
        wake_up = bool(a and a.kind == "alarm" and (a.then or 4 <= now.hour < 12))
        answered = reason != "timeout" and alarm_id not in self.timed_out
        if s.paused is not None and not (wake_up and answered and reason != "snooze"):
            # It broke into a conversation: just carry on where we were. (A wake-up alarm still gets its briefing.)
            rang_at = self.ring_started.pop(alarm_id, None)
            self.timed_out.discard(alarm_id)
            self.record("alarm_stopped", session=s.id, id=alarm_id, reason=reason)
            await self.broadcast_ui({"type": "event", "kind": "ringing", "session": s.id, "id": None})
            self._soon(self._resume_after_alarm(s, s.turns, s.paused.pop("prefix", "")))
            return
        rang_at = self.ring_started.pop(alarm_id, None)
        if a and a.kind == "alarm" and not answered:
            self.timed_out.discard(alarm_id)
            when = rang_at or now
            if a.rings + 1 < ALARM_TRIES:
                again = self.alarms.snooze(a, ALARM_AGAIN_MIN)
                again.rings = a.rings + 1
                self.record("alarm_again", session=s.id, id=again.id, tries=again.rings)
                await self.broadcast_ui({"type": "event", "kind": "ringing", "session": s.id, "id": None})
                return
            first = when - timedelta(minutes=ALARM_AGAIN_MIN * a.rings)
            self.brain.add_missed(missed_words(a, first, self.brain.now()))
            self.record("alarm_missed", session=s.id, id=alarm_id, at=spoken_time(when))
            await self.broadcast_ui({"type": "event", "kind": "ringing", "session": s.id, "id": None})
            return  # no briefing: nobody's there to hear it
        self.record("alarm_stopped", session=s.id, id=alarm_id, reason=reason)
        await self.broadcast_ui({"type": "event", "kind": "ringing", "session": s.id, "id": None})
        if not a or a.kind != "alarm" or reason == "snooze":
            return
        line = ""
        if wake_up and (self.settings["morning_briefing"] or a.then):
            line = await self.morning_briefing(a, now)
        elif a.label:
            line = f"That was your {a.label} alarm."
        if line:
            await self.announce(s, line, urgent=True, give_up_s=120,
                                missed=f"what you wanted to be told when you woke: {a.then}" if a.then else "")
        if s.paused is not None:
            self._soon(self._resume_after_alarm(s, s.turns, s.paused.pop("prefix", "")))

    async def morning_briefing(self, a: Alarm, now: datetime) -> str:
        name = self.settings["user_name"]
        parts = [f"Good morning{', ' + name if name else ''}. It's {spoken_time(now)} on {DAY_NAMES[now.weekday()]}."]
        if a.label:
            parts.append(f"That was your {a.label} alarm.")
        try:
            parts.append(await asyncio.wait_for(self.weather.spoken("today"), timeout=10))
        except Exception:  # noqa: BLE001 - no weather mustn't mean no reminders
            parts.append("I couldn't get the weather this morning.")
        if a.then:
            parts.append(f"You wanted reminding: {a.then.rstrip('.')}.")
        end_of_day = now.replace(hour=23, minute=59).timestamp()
        todays = [x for ts, x in self.alarms.upcoming(time.time(), horizon_s=end_of_day - time.time())
                  if x.kind == "reminder"]
        if todays:
            later = [f"{r.label} at {spoken_time(self.alarms.now_local(self.alarms.next_fire(r) or r.at))}"
                     for r in todays[:4]]
            parts.append(f"Still to come today: {'; '.join(later)}.")
        return " ".join(parts)

    async def _scheduler(self) -> None:
        """Rings alarms in web pages, and keeps bookkeeping right when no device is online."""
        while True:
            try:
                await asyncio.sleep(1.0)
                now = time.time()
                await self.unstick()
                self.note_overdue(now)
                if int(now) % 60 == 0:
                    self.checkup.tick()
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
                    if a.kind == "reminder":  # reminders.py: your sound, then what it is, every 5 minutes until you answer
                        where = next(iter(self.devices()), None) or next((x for x in self.sessions.values() if x.role == "ui"), None)
                        if where is not None and self.reminders.begin(where, a):
                            self.record("alarm_fired", session=where.id, id=a.id, kind=a.kind, label=a.label)
                            self.alarms.fired(a.id, now)
                        continue
                    for ui in [x for x in self.sessions.values() if x.role == "ui"]:
                        await ui.send_json({"type": "alarm_fire", "id": a.id, "kind": a.kind, "label": a.label})
                        ui.ringing = a.id
                    if not self.devices() and any(x.role == "ui" for x in self.sessions.values()):
                        self.alarms.fired(a.id, now)  # it rang on the page (nowhere at all: note_overdue says so)
                if len(self.ui_fired) > 500:
                    self.ui_fired = {k for k in self.ui_fired if k[1] > now - 3600}
                if len(self.fired_cache) > 100:
                    self.fired_cache = dict(list(self.fired_cache.items())[-50:])
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("scheduler tick failed")

    def note_overdue(self, now: float) -> None:
        for a in self.alarms.take_overdue(now):
            if a.kind == "timer":
                continue
            at = spoken_time(self.alarms.now_local(a.at))
            what = (f"your {a.label or a.task[:60]} check at {at}" if a.kind == "check" else
                    missed_words(a, self.alarms.now_local(a.at), self.brain.now()))
            self.brain.add_missed(what)
            self.record("alarm_missed", id=a.id, at=at, why="Buddy or the desk unit was off")

    HEARD_WITHIN_S = 180  # nobody talks to Buddy this long after a check is said: they probably weren't there

    async def _watch_heard(self, what: str) -> None:
        """After a check is said: if nobody talks to Buddy for a few minutes, it counts as missed (reminders repeat instead)."""
        said_at = time.time()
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
        busy = not s.floor.urgent_waiting() and await self.pause_for_alarm(s)
        await s.earcon("chime")
        await asyncio.sleep(1.0)
        if await self.announce(s, text, f"(my scheduled check: {a.label}; I said this on my own. If they ask what I "
                               "was saying, or missed it, say it again.)", urgent=True, missed=what):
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
                await self.lookout.tick()
                board = self.brain._board
                if board is not None:  # the watchdog: a running job with no sign of life says so, once
                    for j in board.stuck_jobs():
                        board.mark_stuck(j)
                        await self.say_later(f"{j['goal']} seems to have stopped moving. Say stop the job, or carry on.", False)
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
                if (local.hour >= 3 and getattr(self, "_selfcheck_day", "") != day and idle > 600  # (also if the Mac slept at 3)
                        and datetime.fromtimestamp(self.selfcheck.report.at, local.tzinfo).strftime("%Y-%m-%d") != day):
                    self._selfcheck_day = day
                    self._soon(self.run_selfcheck())  # a minute or two of replaying your lines, apart from Buddy itself
                if local.hour == 4 and last_daily != day:
                    last_daily = day
                    self.vocab = await asyncio.to_thread(vocab.build, self)  # his own words, fresh each night (3a)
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
            "version": version.UPDATE_NUMBER,
            "test_mode": self.settings.is_temporary("tts_engine"),
            "spend": spend.get(self.settings).summary(),
            "groq": self.groq.status(),
            "keys": self.settings.secret_status(),
            "llm": self.llm_status(),
            "stt": self.stt.status(),
            "listening": {"awake": self.awake, "room": self.room_listening_active()},
            "tts": self.tts.status(),
            "memory": {"count": len(self.memory), "status": self.memory_mgr.last_status},
            "weather_error": self.weather.last_error,
            "music": self.music.status(),
            "launch": self.launch.status(),
            "alarm_sounds": self.sounds.status(),
            "voiceid": self.voiceid.status(float(self.settings["voice_trust_seconds"])),
        }
