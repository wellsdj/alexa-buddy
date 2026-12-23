"""Everything that comes out of Buddy's speaker: its voice, "one sec", sound effects and the other end of a phone call.

Session (hub.py) is the ears and the connection; this is the other half of it. Nothing else should send sound to the
desk unit, apart from music (music.py) and the alarm's own tune (hub._ring_with_sound), which both give way to this.
Who gets to talk, and when, is floor.py.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path

import numpy as np

from .music import DEEP_LEAD_S, deep_buffer
from . import floor, soundset, timing
from .audio import Leveller, peak_db
from .speech import LiveVoice
from .tts import TTSUnavailable

log = logging.getLogger("buddy.mouth")
SR = 16000
BYTES_PER_S = SR * 2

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


async def file_pcm(path: str):
    """A sound file as the board's own sound (16 kHz mono), a little at a time, so it never holds up the loop."""
    from .music import Decoder
    dec = await asyncio.to_thread(Decoder, str(path), SR)
    try:
        while True:
            chunk = await asyncio.to_thread(dec.read)
            if not chunk:
                break
            yield chunk
    finally:
        dec.close()


# After "hey buddy" while it's working on something: these mean drop it. (Buddy's own "hang on, one sec" is in the mic too.)
CALLED_OFF = re.compile(r"\b(?:stop|cancel|never ?mind|forget (?:it|that|about it)|shut up|be quiet|doesn'?t matter|don'?t (?:bother|worry))\b", re.I)
WAKE_SOUND_GAP_S = 2.0  # the start sound never plays twice within this (Dec 2026: it did, very quickly)
WAKE_EPISODE_S = 30.0  # nor twice for one "hey buddy": until Buddy has been idle again (or this long has passed)
_own_wake = {"mtime": None, "pcm": b""}


def own_wake_sound(data_dir) -> bytes:
    """Turn-on sound 1: their own recording, kept on the Mac in data/sounds/wake1.pcm (16 kHz mono, never in the
    public repo). Empty if it isn't there."""
    from pathlib import Path
    f = Path(data_dir) / "sounds" / "wake1.pcm"
    try:
        mtime = f.stat().st_mtime
    except OSError:
        return b""
    if _own_wake["mtime"] != mtime:
        raw = f.read_bytes()[: int(3 * BYTES_PER_S)]
        _own_wake.update(mtime=mtime, pcm=raw[: len(raw) - len(raw) % 2])
    return _own_wake["pcm"]


class Mouth:
    """The speaking half of a Session."""

    def evening_quiet(self) -> bool:
        """After 6pm (until 6am): no "hey buddy" noise and no "didn't hear anything" noise (Dec 2026)."""
        start, end = int(self.hub.settings["evening_quiet_from"]), int(self.hub.settings["evening_quiet_until"])
        hour = self.hub.brain.now().hour
        return start != end and (start <= hour or hour < end if start > end else start <= hour < end)

    async def earcon(self, name: str) -> None:
        if name == "nospeech":
            if not self.evening_quiet() and not self.music_on():
                await self.play_sound(NOTHING_SOUND)  # listened, but you said nothing
            return
        # No beeps when Buddy listens, finishes hearing you or can't hear you: the light shows it.
        # Only alarm and reminder chimes still sound.
        if name in ("chime",):
            await self.send_json({"type": "earcon", "name": name})

    async def play_startup_sound(self) -> None:
        """The "I'm on" sound, streamed like speech so it follows Buddy's volume."""
        await self.play_sound(STARTUP_SOUND)

    def music_on(self) -> bool:
        music = getattr(self.hub, "music", None)
        return bool(music and music.active)


    async def wake_sound(self) -> None:
        """Buddy is sure it heard "hey buddy". Not in the evening (the light is enough then), and not over
        music: the music dipping says it. Never twice in a row: Dec 2026, a quiet "hey buddy" on its own was checked
        (sound), then listened for properly (the same sound again), so it played twice, very quickly."""
        now = time.time()
        last = getattr(self, "wake_sound_played_at", 0.0)
        if now - last < WAKE_SOUND_GAP_S:
            return
        # Dec 2026 (it still played twice sometimes): an unsure "hey buddy" got its sound, was checked (2 to 3 s), and
        # once sure got it again, past the 2 s gap. Now it's once per "hey buddy": not again until Buddy's been idle.
        if now - last < WAKE_EPISODE_S and getattr(self, "idle_at", 0.0) < last:
            return
        if not self.evening_quiet() and not self.music_on():
            self.wake_sound_played_at = now
            await self.play_sound(Mouth.wake_pcm(self))

    def cue_pcm(self, cue: str) -> bytes:
        """One of the sound-language cues (soundset.py) for the chosen style: nothing until a style is chosen, nothing
        over music, nothing in the quiet evening (a problem is the one cue that is still allowed)."""
        name = self.hub.settings["sound_set"]
        if not name or name == "off":
            return b""
        if cue != "error" and (self.evening_quiet() or self.music_on()):
            return b""
        return soundset.pcm(name, cue)

    async def cue(self, cue: str) -> None:
        pcm = self.cue_pcm(cue)
        if pcm:
            await self.play_sound(pcm)

    def wake_pcm(self) -> bytes:
        """The turn-on sound chosen in settings: 1 is their own recording (the default), 2 the original."""
        settings = getattr(getattr(self, "hub", None), "settings", None)
        if settings is not None and str(settings.get("wake_sound", 1)) == "1":
            pcm = own_wake_sound(settings.data_dir)
            if pcm:
                return pcm
        return WAKE_SOUND

    @property
    def state(self) -> str:
        return self.__dict__.get("_state", "idle")

    @state.setter
    def state(self, value: str) -> None:
        if value == "thinking" and self.__dict__.get("_state") != "thinking":
            self.__dict__["thinking_at"] = time.monotonic()
        if value == "idle":
            self.__dict__["idle_at"] = time.time()  # a "hey buddy" after this is a new one (its own sound)
        self.__dict__["_state"] = value

    async def wake_sound_once(self) -> None:
        """The wake noise, unless it was just made for this same "hey buddy"."""
        if time.time() - getattr(self, "wake_sounded_at", 0.0) > 20:
            self.wake_sounded_at = time.time()
            await self.wake_sound()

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
        if self.state == "speaking":
            return  # a new sound replaces the one that's playing: it would cut Buddy (or the phone call) off
        # Don't take the sound effect for someone talking: while it plays (plus its echo in the room),
        # listening ignores it and "hey buddy" / room listening waits.
        dur = len(pcm) / 2 / SR + 0.25
        self.quiet_until = max(self.quiet_until, time.time() + dur)
        self.sound_until = time.monotonic() + dur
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
            stream.second.set()  # "one sec" is said right away: nothing follows it for a while (it waited half a second)
            return
        self.interim_heard = False
        self.interim_task = asyncio.create_task(self._speak(text, False, after="thinking"))

    def working_quietly(self) -> bool:
        """Still working on an answer, with nothing being said: thinking for over a second, or the gap after "one sec, I'll look that
        up" (which counts as speaking: 23 Dec 2026, "hey buddy" there threw the search away)."""
        task, now = self.reply_task, time.monotonic()
        if not self.turn_running or task is None or task.done() or self.ringing:
            return False
        if self.state == "thinking":
            return now - getattr(self, "thinking_at", now) > 1.0
        return self.state == "speaking" and getattr(self, "live_stream", None) is not None and now - getattr(self, "sound_ends", now) > 0.3

    async def hang_on(self) -> None:
        """They said "hey buddy" again while it was working: it did hear them. Then listen to what came after the name, in case it was
        "stop" or "never mind"."""
        now = time.monotonic()
        if now - getattr(self, "hung_on_at", -60.0) < 4.0:
            return
        again, self.hung_on_at = now - getattr(self, "hung_on_at", -60.0) < 30.0, now
        self.hub.record("called_while_working", session=self.id)
        work = self.reply_task
        await self.interim("Still on it, one sec." if again else "Hang on, one sec.")
        self.hub._soon(self._changed_their_mind(work))

    async def _changed_their_mind(self, work) -> None:
        await asyncio.sleep(1.6)
        if work is None or work.done() or work is not self.reply_task:
            return
        try:
            words = str(await self.hub.stt.transcribe(self._take_preroll(2.6), "", 1.5))
        except Exception:  # noqa: BLE001 - couldn't tell: carry on with the answer
            return
        if CALLED_OFF.search(words) and not work.done() and work is self.reply_task:
            self.hub.record("called_off", session=self.id, heard=words)
            await self.stop_speaking()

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
        """Say this now. Only for answers to what was just said: anything else goes through hub.announce, which
        waits its turn (floor.py)."""
        if floor.current.get() is None:
            await self.floor.turn_waits()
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

    async def speak_file(self, path: str, text: str) -> None:
        """Play a finished sound file (the Buddy 2 opening) the way speech is played: same pacing, same volume.
        Like speak(), only for lines that come through hub.announce (floor.py)."""
        if floor.current.get() is None:
            await self.floor.turn_waits()
        await self._after_interim()
        if self.speak_task and not self.speak_task.done():
            self.speak_task.cancel()
        self.speak_task = asyncio.create_task(self._play(file_pcm(path), lambda: text, lambda: False, "idle",
                                                         hold_s=0.5, engine=lambda: "file"))
        self.playing_file = True
        try:
            await self.speak_task
        except asyncio.CancelledError:
            pass
        finally:
            self.playing_file = False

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
        # Keep the board about 0.8 s ahead: never so much that it overflows and drops pieces mid-word.
        # Desk unit software 1.8.13 holds far more, so there it builds up to DEEP_LEAD_S and rides out weak Wi-Fi.
        deep = self.role == "device" and deep_buffer(self)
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
            if answer:
                await floor.before_first_sound(self.floor)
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
                # built up at twice playing speed, so a weak link isn't flooded with one big burst
                lead = min(DEEP_LEAD_S, 0.8 + now - started_at) if deep else 0.8
                if board_end[0] - now > lead:
                    await asyncio.sleep(board_end[0] - now - lead)
                await self.send_audio(seq, part)
                board_end[0] += len(part) / BYTES_PER_S
                self.sound_ends = board_end[0]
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
            # Not when it turned out to be for someone else: that silence lit the unit up for a moment.
            last = leveller.flush()
            if started_at is not None or not (getattr(gaps, "refused", False) or not text_of().strip()):
                await send(last + b"\0" * int(BYTES_PER_S * 0.25), final=True)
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
            line = floor.current.get()
            if line is not None and seq is None:
                line.refused = True  # an answer took over before this was heard at all: it's said afterwards
            raise
        except floor.Refused:
            return  # (whoever is talking now looks after the light)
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
        listen = then_listen_of()
        if listen == "soft" and self.hands_free:
            await self.listen_softly()
        elif listen and self.hands_free:
            # No look-back here: the moment before is Buddy's own voice, which made it think you'd
            # already spoken and answer itself. Give them a bit longer to start instead.
            self.asked_text, self.asked_at = text_of(), time.time()
            # No wake noise here: the light shows it's listening. A noise after every answer was the annoying part.
            await self.start_listening(earcon=False, no_speech_s=8.0, ignore_s=0.35)
            self.follow_up = "question" if text_of().rstrip().endswith("?") else "after"
        else:
            await self.set_state(after)  # "thinking" after a "one sec" line: the answer is on its way

    SOFT_LISTEN_S = 12.0   # after an answer: this long for them to carry on
    NEARBY_S = 180.0       # then this long nearby, for a voice Buddy knows only

    async def listen_softly(self) -> None:
        """After an answer that asked nothing: a few seconds of listening with no light and no noise. Only the voice
        Buddy was talking to, saying something to Buddy, gets an answer (hub._soft_heard); anything else is let go."""
        if self.state != "idle" and self.state != "speaking":
            return
        self.soft_from = time.time()
        await self._soft_listen()

    async def stay_nearby(self) -> bool:
        """The quiet listen ran out (or it was only the TV). Carry on, for a voice Buddy knows, up to NEARBY_S after the
        answer. False: that's the end of it."""
        hub = self.hub
        if (not self.soft_from or time.time() - self.soft_from > self.NEARBY_S or self.state != "idle"
                or not hub.settings["conversation_mode"] or not hub.voiceid_knows_someone() or not hub.awake
                or hub.music.active or hub.guard.mood().strict or self.ringing or self.call is not None):
            self.soft_from = 0.0
            return False
        await self._soft_listen()
        return True

    @property
    def nearby(self) -> bool:
        """Past the first few seconds after an answer: only a voice Buddy is sure of counts now."""
        return time.time() - (self.soft_from or 0.0) > self.SOFT_LISTEN_S + 3

    async def _soft_listen(self) -> None:
        await self.start_listening(silent="soft", earcon=False, no_speech_s=self.SOFT_LISTEN_S, ignore_s=0.35)
        self.follow_up = "soft"
        await self.send_json({"type": "state", "state": "idle"})  # the light stays off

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
