"""Plan S phase 4f: talking over Buddy. With Buddy's own voice taken back out of the mic (the Mac knows what it sent the radio),
"stop" or "hey buddy" can cut it off even from a voice it doesn't know; its own voice alone never can."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from buddy.echo import EchoReference
from buddy.hub import STOP_OVER_BUDDY, Session, barge_clean
from tests.test_plan_s_phase2b import music, pcm_bytes, room, to16, voice

SR = 16000


def run(c):
    return asyncio.run(c)


def scene(person: bool):
    ref = music(2.0)  # what Buddy was saying (the sound sent to the radio)
    heard = room(ref, 0.2)
    if person:
        heard = heard + voice(2.0, 0.3, 1.8)
    clock = [100.0]
    r = EchoReference(clock=lambda: clock[0])
    r.add(pcm_bytes(ref), SR, now=98.0)
    return r, to16(heard)


def rms(x):
    return float(np.sqrt(np.mean((np.asarray(x, np.float64) / 32768) ** 2)))


def check(settings, person, who=None, hears="stop", say="The capital of France is Paris."):
    r, mic = scene(person)
    seen, done = [], []

    async def who_spoke(audio):
        return who or {}

    async def transcribe(audio, prompt, speech_s):
        seen.append(rms(audio))
        return hears if rms(audio) > 0.02 else ""  # the "ears": hears a word only when something real is left in the sound

    async def act(*a, **k):
        done.append(1)
    me = SimpleNamespace(hub=SimpleNamespace(settings=settings, who_spoke=who_spoke, record=lambda *a, **k: None,
                                             stt=SimpleNamespace(transcribe=transcribe)),
                         id="x", state="speaking", barge_checking=True, barge_voiced=1.0, echo=r,
                         speaking_text=say, stop_speaking=act, start_listening=act, cut_in=False)
    run(Session._barge_check(me, mic))
    return bool(done), seen


def test_the_mic_hears_buddy_loud_but_after_cleaning_almost_nothing_is_left():
    r, mic = scene(person=False)
    cleaned, ok, left_db = run(barge_clean(r, mic))
    assert ok and left_db < -14.0 and rms(cleaned) < 0.3 * rms(mic)


def test_someone_saying_stop_over_buddy_stops_it_even_if_buddy_does_not_know_them(settings):
    settings.update({"barge_in": True})
    cut, _ = check(settings, person=True, who={})
    assert cut


def test_buddys_own_voice_alone_never_cuts_it_off_and_nothing_is_even_transcribed(settings):
    settings.update({"barge_in": True})
    cut, seen = check(settings, person=False, who={})
    assert not cut and seen == []  # all that came back was Buddy (so no speech-to-text spent either)


def test_a_stranger_saying_something_that_is_not_a_stop_word_does_not_cut_in(settings):
    settings.update({"barge_in": True})
    cut, _ = check(settings, person=True, who={}, hears="what are we having for tea")
    assert not cut


def test_a_known_voice_still_cuts_in_as_before(settings):
    settings.update({"barge_in": True, "voice_id_threshold": 0.5})
    cut, _ = check(settings, person=True, who={"name": "someone", "score": 0.9}, hears="hang on, I wanted the weather")
    assert cut


def test_without_the_echo_reference_it_is_as_before(settings):
    settings.update({"barge_in": True})
    r, mic = scene(person=True)
    cleaned, ok, db = run(barge_clean(None, mic))
    assert not ok and cleaned is mic
    cleaned, ok, db = run(barge_clean(r, mic[:100]))
    assert not ok


@pytest.mark.parametrize("said, stops", [
    ("stop", True), ("Stop it", True), ("hey buddy stop", True), ("buddy, be quiet", True), ("okay, enough", True),
    ("hold on a sec", True), ("that's enough", True), ("shut up", True), ("quiet please", True),
    ("stop the music in the kitchen and play something", False), ("what time is it", False), ("I stopped for petrol", False),
    ("", False)])
def test_what_counts_as_a_plain_stop(said, stops):
    assert bool(STOP_OVER_BUDDY.search(said)) is stops
