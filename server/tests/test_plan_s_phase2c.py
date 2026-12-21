"""Plan S, phase 2c: confidence over music.

On 20 Dec 2026 a real "hey buddy" over loud music came through as "yeah" and Buddy answered "I'm here if you need me".
And lines like "play some Epic" were heard as "play some Ethic" and acted on. Now the ears' own confidence is
combined with the music and with whether the line made sense as a request: when it's low, Buddy says "Sorry, the music
was loud. Say that again?" and listens again with the music down.
"""
import asyncio
import re
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pytest

from buddy import forbuddy, stt
from buddy.brain import Brain, Conversation
from buddy.forbuddy import Clues, ask_again, sorry_line
from tests.test_quiet_wake import setup

run = asyncio.run


def test_the_ears_report_how_sure_they_were():
    h = stt.Heard("play some music", 0.93)
    assert h == "play some music" and h.confidence == 0.93 and isinstance(h, str)
    assert stt.Heard.of("hello").confidence is None
    assert stt.average_probability([-0.0, -0.1, -0.2]) == pytest.approx((1 + 0.905 + 0.819) / 3, abs=0.01)
    assert stt.average_probability([]) is None  # nothing to go on


def test_clean_transcript_keeps_the_confidence():
    h = stt.Heard("thank you", 0.2)
    out = stt.clean_transcript(h, 2.0)
    assert out == "thank you" and getattr(out, "confidence", None) == 0.2


@pytest.mark.parametrize("conf, text, music, again", [
    (0.95, "play some music", True, False),       # sure: just do it
    (0.35, "play some epic", True, True),         # over music, unsure: a request-shaped line, but a guess
    (0.55, "yeah", True, True),                   # unsure and not even a request
    (0.55, "turn the volume down", True, False),  # a request that matches a rule: 0.55 is enough
    (0.20, "turn the volume down", True, True),   # even a request is a guess at 20%
    (0.50, "yeah", False, False),                 # quiet room: a lower bar
    (0.20, "what's the weather", False, True),
    (None, "play some music", True, False),       # no confidence known (a different ear): never asks
])
def test_when_to_ask_again(conf, text, music, again):
    assert ask_again(Clues(music=music, confidence=conf), text) is again


def test_stop_and_off_never_ask_again():
    assert not ask_again(Clues(music=True, confidence=0.1), "off", always=True)


def test_the_apology_says_why():
    assert "music was loud" in sorry_line(Clues(music=True)) and "music" not in sorry_line(Clues(music=False))


# ---------- the real turn ----------
class Heard(str):
    pass


def with_confidence(text, conf):
    return stt.Heard(text, conf)


def turn(settings, text, conf, music=True):
    hub, s, ws, spoken = setup(settings, "")
    hub.music = SimpleNamespace(active=music, state=SimpleNamespace(level_db=-30.0 if music else None),
                                pause=lambda: None, paused=False)
    heard = []

    async def transcribe(pcm, prompt="", speech_seconds=1.0):
        return with_confidence(text, conf)
    hub.stt.transcribe = transcribe
    s.woken = True
    seen = []
    real = hub.respond

    async def respond(sess, t, **kw):
        seen.append(t)
    hub.respond = respond
    run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5))
    return hub, s, spoken, seen


def test_a_shaky_line_over_music_asks_again_instead_of_acting(settings):
    hub, s, spoken, seen = turn(settings, "play some ethic", 0.31)
    assert spoken == ["Sorry, the music was loud. Say that again?"] and not seen
    assert any(e["event"] == "asked_again" for e in hub.log)


def test_a_clear_line_over_music_is_just_answered(settings):
    hub, s, spoken, seen = turn(settings, "play some epic", 0.97)
    assert seen == ["play some epic"] and not spoken


def test_it_only_asks_once_then_works_with_what_it_has(settings):
    hub, s, spoken, seen = turn(settings, "play some ethic", 0.31)
    assert spoken
    spoken.clear()

    async def again():
        await hub.process_audio(s, np.zeros(32000, np.int16), 1.5)
    run(again())
    assert seen == ["play some ethic"] and not spoken  # the second time it carries on


def test_no_music_and_a_moderate_confidence_just_answers(settings):
    hub, s, spoken, seen = turn(settings, "what time is it", 0.5, music=False)
    assert seen == ["what time is it"] and not spoken


# ---------- never "I'm here if you need me" to a real wake ----------
@pytest.mark.parametrize("said", ["okay", "yeah", "nice", "um", "right", "hmm"])
def test_a_real_wake_with_only_a_stray_word_is_asked_yes(settings, apis, claude, said):
    from tests.test_claude import make_brain
    brain = make_brain(settings, apis, claude)
    r = brain._stray(said, Conversation(), {"woken": True})
    assert r is not None and r.text == "Yes?" and r.follow_up


def test_the_same_word_without_a_wake_is_still_the_gentle_line(settings, apis, claude):
    from tests.test_claude import make_brain
    brain = make_brain(settings, apis, claude)
    r = brain._stray("okay", Conversation(), {"woken": False})
    assert r is not None and r.text.startswith("I'm here")
