"""Saving ElevenLabs credits: a daily budget, long answers stopping after a few sentences, repeats for free."""
import asyncio

import pytest

from buddy import credits
from buddy.speech import LONG_ASK, SpeechStream
from buddy.tts import ElevenLabsTTS, TTSRouter

LONG = "Here is a rather long answer that goes on and on for a while, with plenty of words in it. " * 3


class Voice:
    available, calls, last_error, quota = True, 0, "", None

    async def stream(self, text):
        self.calls += 1
        yield b"\x01\x00" * 4000


def said(router, text):
    async def run():
        return b"".join([c async for c in router.stream(text)])
    return asyncio.run(run())


# ---------- the daily budget ----------
def test_credits_are_counted_at_half_a_credit_a_character_on_the_flash_voice(settings):
    meter = credits.get(settings)
    meter.add(100)
    assert meter.today() == 50
    assert credits.CreditMeter(settings).today() == 50  # still there after a restart


def test_over_the_daily_budget_the_free_voice_takes_over(settings):
    settings.update({"daily_credit_budget": 100})
    meter = credits.get(settings)
    eleven = ElevenLabsTTS(settings)
    assert eleven.available
    meter.add(300)  # 150 credits
    assert not eleven.available
    piper = Voice()
    router = TTSRouter(settings, eleven=eleven, piper=piper)
    said(router, LONG)
    assert piper.calls == 1 and router.last_engine == "piper"


def test_a_new_day_starts_from_nothing(settings):
    settings.update({"daily_credit_budget": 100})
    meter = credits.get(settings)
    meter.add(300)
    meter.day = "2000-01-01"  # yesterday, as far as the meter is concerned
    assert not meter.over() and meter.today() == 0


def test_no_budget_means_no_limit(settings):
    settings.update({"daily_credit_budget": 0})
    credits.get(settings).add(10_000_000)
    assert ElevenLabsTTS(settings).available


def test_recordings_already_saved_still_play_over_the_budget(settings):
    settings.update({"daily_credit_budget": 1})
    voice = Voice()
    router = TTSRouter(settings, eleven=voice, piper=Voice())
    router.record_once(LONG)
    said(router, LONG)  # recorded while there was credit
    credits.get(settings).add(10_000)
    voice.available = False  # what the real one reports once over the budget
    assert said(TTSRouter(settings, eleven=voice, piper=Voice()), LONG) and voice.calls == 1


# ---------- long answers ----------
def answer(speech, text):
    speech.feed(text)
    speech.end()
    out = []
    while not speech.queue.empty():
        item = speech.queue.get_nowait()
        if item is not None:
            out.append(item)
    return out


SEVEN = " ".join(f"This is sentence number {n} of the answer." for n in range(1, 8))


def test_a_long_answer_stops_after_four_sentences_and_offers_the_rest():
    speech = SpeechStream(None)
    spoken = answer(speech, SEVEN)
    assert len(spoken) == 5 and spoken[-1] == "Want me to carry on?"
    assert "sentence number 4" in spoken[3] and "sentence number 5" not in " ".join(spoken)
    assert speech.rest.startswith("This is sentence number 5") and speech.rest.endswith("number 7 of the answer.")


def test_one_short_sentence_over_is_just_said():
    speech = SpeechStream(None)
    spoken = answer(speech, " ".join(f"This is sentence number {n}." for n in range(1, 6)))
    assert len(spoken) == 5 and not speech.rest and "carry on" not in " ".join(spoken)


def test_asked_for_at_length_nothing_is_cut():
    speech = SpeechStream(None)
    speech.cap = 0
    assert len(answer(speech, SEVEN)) == 7


def test_a_set_line_is_never_cut_short():
    speech = SpeechStream(None)
    speech.add_text(SEVEN)
    speech.end()
    assert speech.queue.qsize() == 8 and not speech.rest  # seven sentences and the end marker


@pytest.mark.parametrize("line, long", [
    ("Tell me a story about a dragon", True), ("Explain how rainbows work", True), ("Read me that again", True),
    ("What's the capital of France?", False), ("Who won the match last night?", False),
])
def test_only_a_request_for_length_lifts_the_limit(line, long):
    assert bool(LONG_ASK.search(line)) is long


# ---------- saying it again ----------
def test_a_repeat_replays_the_sound_instead_of_paying_again(settings):
    voice = Voice()
    router = TTSRouter(settings, eleven=voice, piper=Voice())
    first = said(router, LONG)
    again = said(router, LONG)
    assert again == first and voice.calls == 1 and router.last_engine == "elevenlabs (just said)"


def test_sound_from_the_live_voice_is_replayed_too(settings):
    voice = Voice()
    router = TTSRouter(settings, eleven=voice, piper=Voice())
    router.remember("It's sunny today, and warm!", b"\x02\x00" * 500)
    assert said(router, "its sunny today and warm") == b"\x02\x00" * 500 and voice.calls == 0


def test_an_old_recording_is_not_replayed(settings):
    voice = Voice()
    router = TTSRouter(settings, eleven=voice, piper=Voice())
    said(router, LONG)
    key = next(iter(router.recent))
    router.recent[key] = (router.recent[key][0] - router.RECENT_S - 1, router.recent[key][1])
    said(router, LONG)
    assert voice.calls == 2
