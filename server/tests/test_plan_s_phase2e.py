"""Plan S, phase 2e: half-sentences.

On 15 Dec 2026 Wells complained that the thinking light came on while he was still in the middle of a sentence ("remind me
to ..." and a pause to think). Now, when the words so far end on a word that can't end a sentence ("my", "the", "to",
"and", "um", "so"), Buddy waits a little longer before it decides he has finished, and the light stays "listening".
"""
import asyncio
import re

import numpy as np
import pytest

from buddy.listening import trails_off
from buddy.vad import Endpointer
from tests.test_quiet_wake import listen, setup


@pytest.mark.parametrize("text", [
    "Remind me to call my", "set a timer for the", "play something by the", "text mum and", "I want to um",
    "uh, set an alarm so", "can you set an alarm for", "tell me about my", "remind me to", "what is the weather in",
    "Hey buddy, set a timer for my",
])
def test_words_that_stop_on_a_joining_word_are_half_a_sentence(text):
    assert trails_off(text), text


@pytest.mark.parametrize("text", [
    "What time is it?", "Remind me to call mum.", "stop", "off", "turn the light on", "play that", "stop that",
    "set an alarm for seven", "I'm going to bed", "what's the weather like in London?", "", "thank you",
])
def test_whole_sentences_and_short_commands_are_not(text):
    assert not trails_off(text), text


def test_the_pause_can_be_stretched_once_and_resets_when_they_talk_again():
    ep = Endpointer(silence_ms=600, no_speech_s=6.0, on=0.5, off=0.35)
    assert ep.update([0.9] * 20) is None and ep.pause_needed_ms() == 600
    ep.hold(1200)
    assert ep.pause_needed_ms() == 1800
    assert ep.update([0.05] * 25) is None  # 800 ms of quiet: not enough any more
    assert ep.update([0.05] * 40) == "end"
    ep2 = Endpointer(silence_ms=600, no_speech_s=6.0, on=0.5, off=0.35)
    ep2.update([0.9] * 20)
    ep2.hold(1200)
    ep2.update([0.9] * 3)  # they carried on
    assert ep2.pause_needed_ms() == 600


def quiet_chunks(n):
    return [0.05] * n


def test_a_sentence_that_trails_off_keeps_listening_and_the_light_stays_listening(settings):
    hub, s, ws, spoken = setup(settings, "Remind me to call my")
    hub.stt.apis.transcripts.append("Remind me to call my mum at five.")
    listen(hub, s, [0.9] * 30 + quiet_chunks(25) + quiet_chunks(10))  # 0.8 s then 0.3 s more: still waiting
    assert s.state == "listening" and not spoken, "it decided too soon"
    async def more():
        for p in [0.9] * 20 + quiet_chunks(30):  # they carry on, and finish
            await s._on_audio(np.full(512, 300, np.int16), None, [p])
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.3)
    asyncio.run(more())
    assert spoken, "the whole sentence should have been answered"


def test_a_trailing_off_sentence_is_answered_after_the_extra_wait_if_they_say_no_more(settings):
    hub, s, ws, spoken = setup(settings, "what time is it in the")
    listen(hub, s, [0.9] * 30 + quiet_chunks(25) + quiet_chunks(45))  # waited 0.8 s + 1.2 s, then gave up
    assert s.state != "listening"  # no endless wait: it did finish


def test_a_finished_sentence_is_not_delayed(settings):
    hub, s, ws, spoken = setup(settings, "what time is it")
    listen(hub, s, [0.9] * 30 + quiet_chunks(25))
    assert spoken and re.search(r"\d( AM| PM|:)", spoken[0])
