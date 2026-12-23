"""Saving ElevenLabs credits: a daily budget, long answers stopping after a few sentences, repeats for free."""
import asyncio
import time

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
def test_credits_are_counted_at_what_elevenlabs_really_charges(settings):
    meter = credits.get(settings)
    meter.add(100)
    assert meter.today() == 20
    assert credits.CreditMeter(settings).today() == 20  # still there after a restart


def test_over_the_daily_budget_the_free_voice_takes_over(settings):
    settings.update({"daily_credit_budget": 100})
    meter = credits.get(settings)
    eleven = ElevenLabsTTS(settings)
    assert eleven.available
    meter.add(750)  # 150 credits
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


# ---------- the budget follows the account (Dec 2026: "I've already run out for today, after one nice chat") ----------
DAY = 86400


def test_the_daily_share_is_whats_left_this_month_over_the_days_left(settings):
    meter = credits.get(settings)
    meter.set_account(used=3463, limit=30008, resets=time.time() + 26 * DAY - 60)
    assert meter.budget() == int((30008 - 3463) / 26)  # about 1,020 a day, not the old fixed 2,000
    st = meter.status()
    assert st["month_left"] == 30008 - 3463 and st["days_left"] == 26


def test_todays_spending_doesnt_shrink_todays_share(settings):
    meter = credits.get(settings)
    meter.set_account(used=3463, limit=30008, resets=time.time() + 10 * DAY)
    share = meter.budget()
    meter.add(2500)  # 500 credits said today
    meter.set_account(used=3963, limit=30008, resets=time.time() + 10 * DAY)  # the hourly check sees them
    assert meter.budget() == share


def test_a_quiet_day_leaves_more_for_the_next(settings):
    meter = credits.get(settings)
    meter.set_account(used=0, limit=30000, resets=time.time() + 30 * DAY)
    first = meter.budget()
    meter.day = "2000-01-01"  # the next day: nothing was spent yesterday
    meter.set_account(used=0, limit=30000, resets=time.time() + 29 * DAY)
    assert meter.budget() > first


def test_the_share_is_kept_between_sensible_limits(settings):
    meter = credits.get(settings)
    meter.set_account(used=29990, limit=30000, resets=time.time() + 20 * DAY)
    assert meter.budget() == credits.MIN_DAY  # nearly out: still a short chat a day in Buddy's voice
    meter.day = "2000-01-01"
    meter.set_account(used=0, limit=100000, resets=time.time() + 2 * DAY)
    assert meter.budget() == credits.MAX_DAY


def test_without_the_account_the_fixed_budget_is_used(settings):
    settings.update({"daily_credit_budget": 1500})
    assert credits.get(settings).budget() == 1500
    settings.update({"credit_spread": False})
    meter = credits.get(settings)
    meter.set_account(used=0, limit=30000, resets=time.time() + 30 * DAY)
    assert meter.budget() == 1500


def test_running_low_sends_long_things_to_the_free_voice_but_keeps_the_chat(settings):
    settings.update({"daily_credit_budget": 1000, "credit_spread": False})
    meter = credits.get(settings)
    assert meter.allows(LONG)
    meter.add(3250)  # 650 of 1,000: past the saving point
    assert meter.saving()
    assert not meter.allows(LONG) and meter.allows("Yeah, it's half three.")
    piper = Voice()
    router = TTSRouter(settings, eleven=Voice(), piper=piper)
    said(router, LONG)
    assert piper.calls == 1 and router.last_engine == "piper"
    said(router, "Sure, done.")
    assert piper.calls == 1  # the short one stayed in Buddy's own voice


def test_the_price_is_learned_from_the_account(settings):
    """23 Dec 2026: counted at 0.5 while ElevenLabs charged 0.2, so the share was gone by 8 in the morning."""
    meter, resets = credits.get(settings), time.time() + 20 * DAY
    meter.set_account(1000, 30000, resets)
    used = 1000
    for _ in range(6):  # ElevenLabs puts its price up to 0.3
        meter.add(1000)
        used += 300
        meter.set_account(used, 30000, resets)
    assert meter.per_char() == pytest.approx(0.3, abs=0.01) and meter.today() == pytest.approx(1800, abs=60)
    assert credits.CreditMeter(settings).per_char() == meter.per_char()  # still known after a restart


def test_other_things_on_the_account_never_push_it_past_the_list_price(settings):
    meter, resets = credits.get(settings), time.time() + 20 * DAY
    meter.set_account(0, 30000, resets)
    meter.add(100)
    meter.set_account(9000, 30000, resets)  # too little said to tell
    assert meter.per_char() == credits.RATE
    meter.add(600)
    meter.set_account(18000, 30000, resets)
    assert credits.RATE < meter.per_char() <= credits.LIST_RATE


def test_a_new_month_doesnt_upset_the_price(settings):
    meter = credits.get(settings)
    meter.set_account(20000, 30000, time.time() + DAY)
    meter.add(5000)
    meter.set_account(10, 30000, time.time() + 30 * DAY)
    assert meter.per_char() == credits.RATE and meter.rate["used"] == 10


def test_todays_count_from_the_old_price_is_put_right(settings):
    import json
    meter = credits.get(settings)
    meter.path.write_text(json.dumps({"day": meter._today(), "credits": 1200.0}))
    assert credits.CreditMeter(settings).today() == 480  # 2,400 characters, at what they really cost


def test_the_account_check_feeds_the_meter(settings, monkeypatch):
    import httpx
    tts = ElevenLabsTTS(settings)

    def answer(request):
        return httpx.Response(200, json={"character_count": 5000, "character_limit": 30000,
                                         "next_character_count_reset_unix": int(time.time() + 15 * DAY),
                                         "tier": "starter"})
    tts.client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    asyncio.run(tts.refresh_quota())
    meter = credits.get(settings)
    assert meter.status()["month_left"] == 25000 and meter.budget() == int(25000 / 15)
    assert "of today's" in meter.say() and "left this month" in meter.say()
