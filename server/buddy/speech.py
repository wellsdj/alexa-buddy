"""Speaking an answer while it's still being written.

Claude's words arrive a few at a time. They're gathered into sentences and sent on to the voice as
soon as each sentence is complete, and the voice's sound is played as it arrives, so Buddy starts
talking long before the whole answer exists.

ElevenLabs is reached over its WebSocket "stream-input" endpoint (text in as it comes, raw 16 kHz
PCM out, which the ESP32 plays with no decoding). Without ElevenLabs, or if that connection fails
before any sound, each sentence is spoken on its own through the usual voices (ElevenLabs over HTTP,
then the offline Piper voice).

To avoid a gap after the first sentence, playing starts once the first sentence's sound is in and
the second sentence has begun (or the answer has ended). Claude writes far faster than anyone
speaks, so after that the sound stays ahead of the playing.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from typing import AsyncIterator

from . import closers, credits, timing
from .brain import speakable
from .tts import TTSUnavailable, voice_speed

from .dates import NoNotes

log = logging.getLogger("buddy.speech")
ELEVEN_WS = "wss://api.elevenlabs.io/v1/text-to-speech/{voice}/stream-input"
# Claude's spoken answers stop after this many sentences, with "Want me to carry on?", unless they were asked for at
# length (a story, an explanation...). Spoken words cost credits; the rest is kept for "carry on".
SECOND_SENTENCE_S = 0.5  # how long a very short first sentence ("Yes.") waits for the second one to begin
LONG_ENOUGH = 16  # letters: a first sentence this long takes over a second to say, and the next one is here by then
MAX_SENTENCES = 4
LOOKED_UP = 3  # sentences for something looked up on the web (asked for in two; the rest is kept, without offering it)
SHORT_TAIL = 120  # one short last sentence past the limit is just said
LONG_ASK = re.compile(r"\b(stor(y|ies)|poem|rhyme|song lyrics|lyrics|essay|in detail|detailed|in depth|explain|"
                      r"everything|walk me through|step by step|read (me|it|that|this|out)|go through|recipe|"
                      r"how (do|does|did|would|can|to)|tell me (all|more|about)|summar(y|i[sz]e)|list)\b", re.I)
_SENTENCE_END = re.compile(r"(?<=[.!?…])[\"')\]]*(?:\s+|(?=[A-Z][a-z]))")  # also ".Right" with no space


class Sentences:
    """Turns a trickle of words into whole sentences."""

    def __init__(self):
        self.buf = ""

    def feed(self, text: str) -> list[str]:
        self.buf += text
        out = []
        while True:
            m = _SENTENCE_END.search(self.buf)
            if not m:
                break
            out.append(self.buf[:m.end()].strip())
            self.buf = self.buf[m.end():]
        return [s for s in out if s]

    def flush(self) -> list[str]:
        rest, self.buf = self.buf.strip(), ""
        return [rest] if rest else []


class LiveVoice:
    """One ElevenLabs WebSocket: open it early (warm), send sentences, read the sound back."""

    def __init__(self, settings):
        self.settings = settings
        self.ws = None
        self.opened_at = 0.0
        self.error = ""

    async def open(self) -> None:
        from websockets.asyncio.client import connect
        s = self.settings
        key = s.secret("ELEVENLABS_API_KEY")
        if not key:
            raise TTSUnavailable("no ElevenLabs key")
        url = (ELEVEN_WS.format(voice=s["elevenlabs_voice_id"])
               + f"?model_id={s['elevenlabs_model']}&output_format=pcm_16000&inactivity_timeout=60")
        self.ws = await asyncio.wait_for(connect(url, additional_headers={"xi-api-key": key},
                                                 max_size=2 ** 22, open_timeout=5), timeout=6)
        await self.ws.send(json.dumps({
            "text": " ",
            "voice_settings": {"stability": 0.45, "similarity_boost": 0.8, "style": 0.0, "use_speaker_boost": True,
                               "speed": voice_speed(s)},
            # Start making sound after 50 characters instead of the default 120: sooner first sound.
            "generation_config": {"chunk_length_schedule": [80, 120, 200, 260]},
        }))
        self.opened_at = time.monotonic()

    def fresh(self) -> bool:
        return self.ws is not None and time.monotonic() - self.opened_at < 50  # it closes after 60 s idle

    async def send(self, text: str, flush: bool = False) -> None:
        credits.get(self.settings).add(len(text.strip()) + 1)
        await self.ws.send(json.dumps({"text": text.strip() + " ", **({"flush": True} if flush else {})}))

    async def end(self) -> None:
        await self.ws.send(json.dumps({"text": ""}))  # no more text: finish and close

    async def audio(self) -> AsyncIterator[bytes]:
        """The sound, read off the socket as fast as it comes and held here until it's played. Reading only as fast
        as the speaker plays left the connection unserviced, and a long answer was cut off ("keepalive ping
        timeout"). Two minutes of speech is under 4 MB."""
        got: asyncio.Queue = asyncio.Queue()

        async def pump():
            try:
                async for chunk in self._read():
                    got.put_nowait(chunk)
                got.put_nowait(None)
            except Exception as e:  # noqa: BLE001 - handed on to whoever is playing it
                got.put_nowait(e)

        reader = asyncio.create_task(pump())
        try:
            while (item := await got.get()) is not None:
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            reader.cancel()

    async def _read(self) -> AsyncIterator[bytes]:
        carry = b""
        async for raw in self.ws:
            msg = json.loads(raw)
            if msg.get("audio"):
                data = carry + base64.b64decode(msg["audio"])
                cut = len(data) - len(data) % 2
                carry = data[cut:]
                if cut:
                    yield data[:cut]
            elif msg.get("error") or (msg.get("message") and not msg.get("isFinal")):
                self.error = str(msg.get("message") or msg.get("error"))[:200]
                raise TTSUnavailable(f"ElevenLabs live: {self.error}")
            if msg.get("isFinal"):
                break

    async def close(self) -> None:
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass
            self.ws = None


class SpeechStream:
    """Text goes in (bit by bit, or all at once); sound comes out, ready to play."""

    def __init__(self, hub, timer: "timing.TurnTimer | None" = None, live: LiveVoice | None = None,
                 allowed: "asyncio.Task | None" = None):
        """allowed: the "was that said to me?" check. The answer is written and turned into sound while it runs, so
        it's ready to go, but nothing is played until the check is over (and nothing at all if it says no)."""
        self.hub = hub
        self._claude_began = False  # Claude's own first sentence has been seen (a set greeting before it doesn't count)
        self.allowed = allowed
        self.timer = timer
        self.live = live  # a warm WebSocket, if one was opened when the wake word fired
        self.sentences = Sentences()
        self.notes = NoNotes()
        self.queue: asyncio.Queue[str | None] = asyncio.Queue()
        self.text = ""  # everything said so far (for the chat and for "carry on")
        self.started = False  # the first words have arrived
        self.ended = False
        self.n_sentences = 0
        self.second = asyncio.Event()  # the second sentence has begun, or the answer is over
        self.then_listen = False
        self.engine = ""
        self.gaps = 0
        self.played = False  # some of it has gone to the speaker
        self.refused = False  # it was said to someone else, so none of it will
        self.cap = MAX_SENTENCES  # 0 = no limit
        self.held: list[str] = []  # sentences past the cap, not spoken
        self.offer_rest = True  # "Want me to carry on?" when it was cut short
        self.rest = ""  # what was left unsaid (for "carry on")
        self._capping = True
        self.trim_dates = True  # "Friday the 18th" is said as "Friday", unless the date is what they asked for
        self.live_on = False
        self.audio = bytearray()  # the live voice's sound, kept so "say that again" is free
        self.heard = ""  # what was said to Buddy (to tell "I'll stay quiet" as an answer from staying quiet)
        self.hushed = False  # the answer was only "that wasn't for me": none of it is said
        self.offer = ""  # an offer ("Want me to...?") waiting to see whether anything follows it
        self.claim_gate = None  # honesty.ClaimGate: "Added it" waits here until a tool really has
        self.dropped_filler = 0  # "What can I do for you?" lines left unsaid

    def short(self) -> None:
        """This answer was looked up: keep it to the point, and don't ask whether to carry on."""
        self.cap, self.offer_rest = self.n_sentences + LOOKED_UP, False  # ("one sec" was a sentence too)

    # ---------- text in ----------
    def feed(self, delta: str) -> None:
        """A few more words from Claude."""
        if self.ended:
            return
        delta = self.notes.feed(delta or "")
        if not delta:
            return
        if not self.started:
            self.started = True
            timing.mark("haiku_first_token")
        if self.n_sentences >= 1 and delta.strip():
            self.second.set()
        for s in self.sentences.feed(delta):
            self._sentence(s)

    def add_text(self, text: str) -> None:
        """A whole piece of text at once (a greeting, or an answer that wasn't streamed)."""
        text = text if text.endswith(" ") else text + " "
        if self.sentences.buf and not self.sentences.buf[-1].isspace():
            text = " " + text  # never glued onto the end of the sentence before
        self._capping = False  # only Claude's own streamed answer is cut short, never a set line
        try:
            self.feed(text)
        finally:
            self._capping = True

    def round_written(self) -> None:
        """One round of Claude's writing is over (a tool may run next): its last sentence is checked now."""
        if self.ended:
            return
        for s in self.sentences.feed(self.notes.rest()):
            self._sentence(s)
        for s in self.sentences.flush():
            self._sentence(s)

    def all_written(self) -> None:
        """Claude has finished writing: the last sentence goes to the voice now, not when the turn is wrapped up."""
        if self.ended:
            return
        for s in self.sentences.feed(self.notes.rest()):
            self._sentence(s)
        for s in self.sentences.flush():
            self._sentence(s)
        self._release_held()
        self.second.set()

    def end(self) -> None:
        if self.ended:
            return
        for s in self.sentences.feed(self.notes.rest()):
            self._sentence(s)
        for s in self.sentences.flush():
            self._sentence(s)
        self._release_held()
        self.ended = True
        self.second.set()
        self.queue.put_nowait(None)

    def _release_held(self) -> None:
        """The answer is all in: a single short sentence over the limit is said; more than that is saved for "carry on"."""
        held, self.held = self.held, []
        if not held:
            return
        if len(held) == 1 and len(held[0]) <= SHORT_TAIL:
            self._sentence(held[0], capped=False)
            return
        self.rest = " ".join(held)
        if self.offer_rest:
            self._sentence("Want me to carry on?", capped=False)

    def _sentence(self, s: str, capped: bool = True, gated: bool = True) -> None:
        s = speakable(s, dates=self.trim_dates)
        if not s:
            return
        if capped and self._capping:
            # Claude's own streamed words (never a set line): no filler question on the end, and no "added it"
            # until it really has been.
            if closers.is_filler(s) and self.n_sentences:
                self.dropped_filler += 1
                return
            if self.offer:  # it wasn't the end after all: say it, in its place
                offer, self.offer = self.offer, ""
                self._say(offer)
            if closers.is_offer(s) and self.n_sentences:
                self.offer = s  # said only if something follows it; on the end it's dropped
                return
            if closers.is_narration(s):  # "let me search deeper": not said, just get on with it
                self.dropped_filler += 1
                return
            if self.hushed or (not self.n_sentences and closers.stays_out(s, self.heard)):
                self.hushed = True  # "that wasn't for me, I'll stay quiet": then it does
                return
            if not self._claude_began:  # not every answer opens with their name (Plan S 4c)
                self._claude_began = True
                s = closers.drop_name_opener(s, getattr(getattr(self.hub, "settings", None), "get", lambda *_: "")("user_name", ""))
            gate = self.claim_gate
            if gated and gate is not None:
                if gate.say is None:
                    gate.say = lambda held: self._sentence(held, gated=False)
                if gate.hold(s):
                    return
        if capped and self._capping and self.cap and self.n_sentences >= self.cap:
            self.held.append(s)
            return
        self._say(s)

    def _say(self, s: str) -> None:
        self.n_sentences += 1
        if self.n_sentences == 1 and self.timer:
            self.timer.mark("first_sentence")
        self.text = f"{self.text} {s}".strip()
        self.queue.put_nowait(s)

    # ---------- sound out ----------
    async def pcm(self) -> AsyncIterator[bytes]:
        first = True
        async for chunk in self._sound():
            if first:
                first = False
                if self.timer:
                    self.timer.mark("tts_first_byte")
                # Don't start until the second sentence is on its way (or there isn't one), so Buddy
                # doesn't stop after the first sentence and wait. Only for a moment, though: the board has the
                # whole first sentence to play while the next one arrives.
                try:
                    await asyncio.wait_for(self.second.wait(), timeout=0.05 if len(self.text) >= LONG_ENOUGH else SECOND_SENTENCE_S)
                except asyncio.TimeoutError:
                    pass
                if self.allowed is not None:
                    done, _ = await asyncio.wait({self.allowed}, timeout=4.0)
                    if done and not self.allowed.cancelled() and not self.allowed.exception() \
                            and self.allowed.result() is False:
                        self.refused = True
                        return  # it was said to someone else: not a word
                self.played = True
            if self.live_on and len(self.audio) < 4_000_000:
                self.audio += chunk
            yield chunk

    async def _sound(self) -> AsyncIterator[bytes]:
        s = self.hub.settings
        eleven = getattr(self.hub.tts, "eleven", None)
        use_live = (s["tts_engine"] in ("auto", "elevenlabs") and eleven is not None and eleven.available)
        if use_live:
            got_any = False
            self.live_on = True
            try:
                async for chunk in self._live_sound():
                    got_any = True
                    yield chunk
                self.engine = "elevenlabs live"
                return
            except Exception as e:  # noqa: BLE001 - fall back to one sentence at a time
                if got_any:
                    log.warning("ElevenLabs live stopped part way: %s", e)
                    return
                log.warning("ElevenLabs live unavailable (%s); speaking sentence by sentence", e)
                self.live_on = False
                self.audio.clear()
        async for chunk in self._sentence_by_sentence():
            yield chunk

    async def _live_sound(self) -> AsyncIterator[bytes]:
        live, self.live = self.live, None
        if live is None or not live.fresh():
            if live is not None:
                await live.close()
            live = LiveVoice(self.hub.settings)
            await live.open()
        self.sent: list[str] = []
        self.all_taken = False  # the live voice took the "that's all" marker: the backup mustn't wait for it
        timer = self.timer

        async def writer():
            first = True
            while True:
                s = await self.queue.get()
                if s is None:
                    self.all_taken = True
                    await live.end()
                    return
                if first and timer:
                    timer.mark("tts_sent")
                self.sent.append(s)
                await live.send(s, flush=first)  # the first sentence goes straight away
                first = False

        w = asyncio.create_task(writer())
        try:
            async for chunk in live.audio():
                yield chunk
            await w
        finally:
            if not w.done():
                w.cancel()
            await live.close()

    async def _sentence_by_sentence(self) -> AsyncIterator[bytes]:
        """No live voice: each sentence on its own (the usual ElevenLabs request, or the offline voice).
        Sentences the live voice already took aren't lost: they're said again here."""
        todo = list(getattr(self, "sent", []))
        first = True
        while True:
            if not todo and getattr(self, "all_taken", False):
                break
            s = todo.pop(0) if todo else await self.queue.get()
            if s is None:
                break
            if first and self.timer:
                self.timer.mark("tts_sent")
            first = False
            async for chunk in self.hub.tts.stream(s):
                yield chunk
            self.engine = self.hub.tts.last_engine
