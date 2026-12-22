"""The waits found with a stopwatch (22 Dec 2026): each one was Buddy waiting for something it didn't need to."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import numpy as np

from buddy import misheard, smalltalk
from buddy.brain import Conversation
from buddy.claude import ClaudeLLM
from buddy.listening import trails_off
from buddy.speech import LONG_ENOUGH, SECOND_SENTENCE_S, SpeechStream
from buddy.stt import LocalSTT
from tests.test_benchmark_fixes import soft
from tests.test_flow_speed import whole_way

run = asyncio.run


def pausing(settings, words, quiet_blocks, speech_s=1.0, begun=0):
    """A session gone quiet for some 32 ms blocks, with these words written down. Returns what Claude was begun on."""
    hub, s, ws, spoken = soft(settings, "x")
    asked, s.follow_up = [], ""

    async def begin(sess, text, *a):
        asked.append(text)
        return {}
    hub.begin_early = begin

    async def go():
        t = asyncio.get_running_loop().create_future()
        t.set_result(words)
        s.begun_n, s.silent = begun, "soft"
        s.early = {"task": t, "speech_chunks": 1, "audio": np.zeros(16000, np.int16), "thought": False}
        s.endpointer = SimpleNamespace(speech_chunks=1, silent_run=quiet_blocks, chunk_s=0.032, started=True, speech_seconds=speech_s)
        s._think_early(s.early)
        await asyncio.sleep(0)
        first = list(asked)
        s.endpointer.silent_run = 9
        s._think_early(s.early)
        await asyncio.sleep(0.01)
        return first, list(asked)
    return run(go())


def test_words_without_a_full_stop_still_get_an_early_start(settings):
    """"Eight o'clock, ring the dentist" was written down with no full stop, so Claude wasn't asked until the very end."""
    first, later = pausing(settings, "Eight o'clock ring the dentist", 4)
    assert first == [] and later == ["Eight o'clock ring the dentist"]


def test_half_a_sentence_is_still_not_sent_off(settings):
    assert pausing(settings, "remind me to call my", 4) == ([], [])
    assert pausing(settings, "um okay", 4) == ([], [])


def test_a_long_question_isnt_written_down_in_the_gaps_between_words(settings):
    hub, s, ws, spoken = soft(settings, "x")
    began = []

    class Ears:
        async def transcribe(self, *a):
            began.append(1)
            return "x"
    hub.stt = Ears()

    async def go(speech_s, blocks):
        began.clear()
        s.early, s.silent, s.capture = None, "soft", [np.zeros(1600, np.int16)]
        s.endpointer = SimpleNamespace(speech_chunks=1, silent_run=blocks, chunk_s=0.032, started=True, speech_seconds=speech_s)
        s._maybe_transcribe_early()
        await asyncio.sleep(0.01)
        return len(began)
    assert run(go(1.0, 2)) == 1   # a short one: at the first hint of quiet
    assert run(go(8.0, 2)) == 0   # a long one: that's only a gap between words
    assert run(go(8.0, 4)) == 1


def test_words_nobody_wants_any_more_arent_written_down_first(settings):
    ears = LocalSTT(settings)
    ears.available = lambda: True
    done, gate = [], threading.Event()

    def decode(pcm):
        gate.wait(2)
        done.append(len(pcm))
        return f"words {len(pcm)}"
    ears._decode = decode

    async def go():
        a = asyncio.create_task(ears.transcribe(np.zeros(4000, np.int16)))
        await asyncio.sleep(0.05)
        b = asyncio.create_task(ears.transcribe(np.zeros(5000, np.int16)))
        await asyncio.sleep(0.05)
        b.cancel()  # they carried on talking
        c = asyncio.create_task(ears.transcribe(np.zeros(6000, np.int16)))
        await asyncio.sleep(0.05)
        gate.set()
        assert await c == "words 6000" and await a == "words 4000"
    run(go())
    assert done == [4000, 6000]


def test_a_correction_uses_its_early_start(settings):
    """"No, I said Austria" is asked as "What's the capital of Austria?", so that is what must be begun early."""
    hub, s, ws, spoken = soft(settings, "x")
    now = time.time()
    hub.conv.history = [{"role": "user", "content": "What's the capital of Australia?", "t": now},
                        {"role": "assistant", "content": "Canberra.", "t": now}]
    before = [dict(m) for m in hub.conv.history]
    said = "No, I said Austria."
    meant, conv = hub._would_mean(said)
    assert conv.history == [] and hub.conv.history == before  # only looked, nothing changed
    assert run(hub._understood(s, said)) == meant and "Austria?" in meant and hub.conv.history == []


def test_words_he_has_put_right_before_are_begun_put_right(settings):
    hub, s, ws, spoken = soft(settings, "x")
    hub.misheard.learn("lemon", "alarm")
    said = "Set a lemon for seven tomorrow."
    meant, conv = hub._would_mean(said)
    assert conv is hub.conv and run(hub._understood(s, said)) == meant


def test_the_early_answer_is_used_for_a_put_right_line(settings, monkeypatch):
    monkeypatch.setattr(misheard.MisheardStore, "apply",
                        lambda self, t: (t.replace("skye", "sky"), ["skye"] if "skye" in t else []))
    hub, c = whole_way(settings, "Tell me about the colour of the skye.", "Tell me about the colour of the skye.")
    assert len(c.requests) == 1 and hub.conv.last_reply == "It scatters blue light most."


def test_small_talk_in_a_real_conversation_gets_an_early_start(settings):
    """"I'm so bored" mid-chat goes to Claude, not Groq, and it wasn't begun early."""
    hub, s, ws, spoken = soft(settings, "x")
    conv = Conversation()
    line = "I'm so bored."
    assert smalltalk.is_small_talk(line)
    hub.brain.groq = SimpleNamespace(ready=lambda: True)
    assert not hub.brain._for_claude(line, conv)  # out of the blue: Groq's
    conv.last_intent, conv.last_active = "llm", time.time()
    assert hub.brain._for_claude(line, conv)
    hub.brain.groq = None
    assert hub.brain._for_claude(line, Conversation())  # no Groq: Claude's


def test_after_hey_buddy_a_quick_yes_isnt_enough(settings):
    """Haiku's quick yes was only checked on follow-ups. "Hey buddy" said to a friend still goes by Sonnet."""
    hub, s, ws, spoken = soft(settings, "x")
    quicks = []

    async def addressed(text, last, since, quick=False):
        quicks.append(quick)
        return quick
    hub.judge.addressed = addressed

    async def go():
        return await hub._start_judge("Hey buddy so I was telling her that the thing about the match was completely wrong", follow_up=False)
    assert run(go()) is False and quicks == [False]


def test_three_connections_are_opened_ahead(settings, monkeypatch):
    llm, asked = ClaudeLLM(settings), []

    async def listing(limit):
        asked.append(limit)
    monkeypatch.setattr(llm, "ready", lambda: True)
    monkeypatch.setattr(llm, "_api", lambda: SimpleNamespace(models=SimpleNamespace(list=listing)))
    run(llm.warm())
    run(llm.warm())  # (again within 20 s: they're still open)
    assert len(asked) == 3


def test_a_long_enough_first_sentence_doesnt_wait_for_the_next_one():
    """It takes over a second to say, so there's no need to hold it back. A bare "Yes." still waits for its second half."""
    def first_sound_after(text):
        speech = SpeechStream(None)

        async def sound():
            yield b"\0\0"
        speech._sound = sound

        async def go():
            speech._say(text)
            t0 = time.monotonic()
            async for _ in speech.pcm():
                return time.monotonic() - t0
        return run(go())
    assert len("The ball costs 5p.") >= LONG_ENOUGH and first_sound_after("The ball costs 5p.") < 0.2
    assert first_sound_after("Yes.") >= SECOND_SENTENCE_S * 0.9


def test_quarter_to_is_a_whole_time():
    assert not trails_off("Actually make it quarter to") and not trails_off("make it ten to")
    assert trails_off("change it from five to") and trails_off("I want to go to") and trails_off("remind me to call my")
