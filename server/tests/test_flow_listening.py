"""The flow, part 2 (22 Dec 2026): his voice, not the room; carrying on without "hey buddy"; "did you hear that?"."""
from __future__ import annotations

import asyncio
import time

import numpy as np
import pytest

from buddy import earshot, forbuddy
from buddy.forbuddy import Clues
from buddy.wakeguard import Mood
from tests.test_listen_fixes import setup, voice

run = asyncio.run
SOUND = np.zeros(16000, np.int16)


# ---------- faint wakes and fragments ----------
def words(kind, text, **clues):
    return forbuddy.decide_words(kind, text, Clues(**clues), Mood()).verdict


def test_a_faint_hit_needs_the_words_to_say_buddy():
    assert words("wake", "we should probably leave soon", score=0.3) == "ignore"
    assert words("wake", "what time does it open", score=0.3) == "ignore"
    assert words("wake", "hey buddy what time is it", score=0.2) == "answer"   # his quiet calls still work
    assert words("wake", "what time is it", score=0.3, voice=True) == "answer"  # his voice, asking for something
    assert words("wake", "I think it was over there", score=0.6) == "judge"


def test_a_strangers_fragment_is_the_room():
    assert words("context", "the commissioner", score=0.9, voice=False) == "ignore"
    assert words("context", "what's the weather like", score=0.9, voice=False) == "judge"
    assert words("context", "the commissioner", score=0.9, voice=None) == "judge"


@pytest.mark.parametrize("who,known,stranger", [
    ({"name": "Alex", "score": 0.5, "speech_s": 3}, True, False),
    ({"name": "", "best": "Alex", "score": 0.29, "speech_s": 3}, None, False),   # nearly: probably them
    ({"name": "", "best": "Alex", "score": 0.1, "speech_s": 3}, False, True),
    ({"name": "", "best": "Alex", "score": 0.1, "speech_s": 0.9}, False, False),  # too short to call anyone a stranger
    ({}, None, False)])
def test_probably_you_is_not_a_stranger(settings, who, known, stranger):
    hub, *_ = setup(settings, "")
    settings.update({"voice_id_threshold": 0.35})
    assert hub.known_voice(who) is known and bool(hub.stranger(who)) is stranger


# ---------- conversation mode ----------
def nearby(hub, s, ago):
    hub.voiceid_knows_someone = lambda: True
    hub.set_awake(True)
    s.soft_from, s.state = time.time() - ago, "idle"


def test_it_stays_nearby_for_three_minutes_then_stops(settings):
    hub, s, ws, spoken = setup(settings, "")

    async def go(ago):
        nearby(hub, s, ago)
        return await s.stay_nearby(), s.silent
    assert run(go(60)) == (True, "soft")
    assert s.nearby
    s.silent = None
    assert run(go(200))[0] is False


def test_it_doesnt_stay_nearby_without_a_voice_it_knows_or_over_music(settings):
    hub, s, ws, spoken = setup(settings, "")
    nearby(hub, s, 60)
    hub.voiceid_knows_someone = lambda: False
    assert run(s.stay_nearby()) is False


def later(settings, heard, who, ago=60):
    hub, s, ws, spoken = setup(settings, heard)
    voice(hub, who)
    nearby(hub, s, ago)
    s.state = "thinking"
    answered = []

    async def respond(sess, text, judge=None, **kw):
        if judge is None or await judge:
            answered.append(text)
    hub.respond = respond
    run(hub.process_audio(s, SOUND, 1.5, silent="soft"))
    return hub, s, answered


def test_a_minute_later_his_voice_still_needs_no_hey_buddy(settings):
    assert later(settings, "what about neutron stars", "Alex")[2] == ["what about neutron stars"]


def test_a_minute_later_the_tv_is_ignored_and_it_keeps_listening_for_him(settings):
    hub, s, answered = later(settings, "what about the final score", None)
    assert answered == [] and s.state == "listening" and s.silent == "soft"


def test_hey_buddy_on_its_own_while_nearby_wakes_it(settings):
    """It used to be dropped: only "hey buddy" and nothing after it left no words to answer."""
    hub, s, answered = later(settings, "Hey buddy.", "Alex")
    assert s.state == "listening" and not s.silent


def test_news_can_be_said_while_its_only_nearby(settings):
    hub, s, ws, spoken = setup(settings, "")

    async def go():
        nearby(hub, s, 1)
        await s.stay_nearby()
        before = s.floor.doing()
        s.endpointer.started = True
        return before, s.floor.doing()
    assert run(go()) == ("idle", "listening")


# ---------- did you hear that? ----------
@pytest.mark.parametrize("said", ["Did you hear that?", "what did I just say", "did you hear what I just said", "Do what I said."])
def test_ways_of_asking(said):
    assert earshot.ASKS.match(said)


@pytest.mark.parametrize("said", ["did you hear that new song by them", "what did I say about Friday", "did you hear about the match"])
def test_other_questions_are_left_alone(said):
    assert not earshot.ASKS.match(said)


def test_five_minutes_and_no_more():
    now = [1000.0]
    e = earshot.Earshot(clock=lambda: now[0])
    for _ in range(12):
        e.feed(np.ones(1600, np.int16), True)
    for _ in range(10):
        e.feed(np.zeros(1600, np.int16), False)
    assert len(e.newest()) == 1
    now[0] += 299
    assert len(e.newest()) == 1
    now[0] += 2
    assert e.newest() == [] and not e.pieces


def test_only_his_own_words_come_back(settings):
    hub, s, ws, spoken = setup(settings, "")
    mum, him = np.full(16000, 1, np.int16), np.full(16000, 2, np.int16)
    now = time.time()
    s.earshot.pieces.extend([(now - 9, him), (now - 5, mum)])
    hub.voiceid.identify = lambda pcm, *a: {"name": "Alex" if pcm[0] == 2 else "", "score": 0.5}
    heard = []

    async def transcribe(pcm, *a):
        heard.append(int(pcm[0]))
        return "I wonder how tall the Shard is"
    hub.stt.transcribe = transcribe
    assert run(hub._heard_before(s)) == "I wonder how tall the Shard is"
    assert heard == [2]  # nobody else's words were even written down
