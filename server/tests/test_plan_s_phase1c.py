"""Plan S, phase 1c: a smart "say that again".

In the 13-20 Dec chats Wells asked Buddy to repeat things and got the whole long message four times in a row, because
Buddy had no idea what "the last bit" meant, and an error message got read out again each time. Now:
  "again" / "say that again"   -> the last answer, as it was said
  "the last bit"              -> just its last sentence (and "again" after that is still the whole answer)
  "slower"                    -> the same words, said more slowly
  "just the number"           -> only the number
  an error message            -> said again once; after that, one short line
"""
import asyncio
import contextvars
from datetime import datetime

import pytest

from buddy import intents, tts
from buddy.brain import Conversation
from buddy.skills.repeat import last_bit, only_the_number, summarise_error
from tests.test_claude import make_brain

run = asyncio.run

LAST = "From there it's a ten minute walk to Pine Street."
LONG = ("Your train is the 9:15 from Hilltown. It gets into the city at 9:41, and then the blue line takes you "
        "to the market. " + LAST)
WEATHER = "At the moment in Hilltown it's 8 °C, mostly clear and feels more like 4. Today's high will be 9."
ERROR = ("Spotify wouldn't do that just now, and I tried twice. Try again in a moment, or open the Spotify app on the "
         "Mac and check it's signed in.")


def intent(said):
    it = intents.match(said, datetime.now())
    return (it.name, it.args) if it else None


@pytest.mark.parametrize("said", [
    "say that again", "again", "repeat that", "um, say that again please", "what did you say", "pardon",
    "come again", "can you repeat that", "what was that", "say it again", "repeat",
])
def test_every_ordinary_way_of_asking_for_it_again(said):
    assert intent(said) == ("repeat", {"what": "all"}), said


@pytest.mark.parametrize("said", [
    "the last bit", "say the last bit again", "what was the last bit", "just the last bit", "the last part",
    "the last bit again please", "what was the last part", "say the last bit",
])
def test_the_last_bit(said):
    assert intent(said) == ("repeat", {"what": "last_bit"}), said


@pytest.mark.parametrize("said", [
    "slower", "say that slower", "say it more slowly", "can you say that a bit slower",
    "say that again slowly", "a bit slower please", "more slowly",
])
def test_slower(said):
    assert intent(said) == ("repeat", {"what": "slower"}), said


@pytest.mark.parametrize("said", [
    "just the number", "only the number", "what was the number", "the number again", "say the number",
    "just the number please", "what was the number again",
])
def test_just_the_number(said):
    assert intent(said) == ("repeat", {"what": "number"}), said


@pytest.mark.parametrize("said", [
    "play that song again", "set the alarm again", "say that again to mum", "tell me the last bit of the film plot",
    "slow down the music", "the number of the bus is what", "what was the number you texted", "again and again",
    "text mum slower", "what is the last bit of the alphabet",
    "can you talk a bit slower", "speak slower from now on", "slow down",  # these change the speaking speed for good
])
def test_things_that_are_something_else_are_left_alone(said):
    it = intents.match(said, datetime.now())
    assert it is None or it.name != "repeat", said


# ---------- the pieces ----------
def test_the_last_bit_is_the_last_sentence():
    assert last_bit(LONG) == LAST
    assert last_bit("Done.") == "Done."
    assert last_bit("Quiet. Very quiet.  ") == "Very quiet."
    assert last_bit("Where to? ") == "Where to?"


def test_just_the_number():
    assert only_the_number(WEATHER) == "8 °C"  # the first one, with its unit
    assert only_the_number("Right now it's 10:26 AM.") == "10:26 AM"
    assert only_the_number("Volume 5.") == "5"
    assert only_the_number("Music at 40 percent.") == "40 percent"
    assert only_the_number("Nothing to see.") == ""


def test_an_error_is_summed_up_in_one_short_line():
    line = summarise_error(ERROR)
    assert line != ERROR and len(line.split()) <= 14 and "Spotify wouldn't do that just now" in line


# ---------- the whole conversation ----------
def ask(brain, conv, said):
    return run(brain.handle(said, conv))


def say(conv, text, intent=""):
    """Buddy said this (as the brain would have recorded it)."""
    conv.add("assistant", text)
    conv.last_intent = intent


def test_again_says_the_last_answer_as_it_was(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    say(conv, LONG)
    r = ask(brain, conv, "say that again")
    assert r.text == LONG and r.intent == "repeat" and not claude.requests


def test_the_last_bit_then_again_is_still_the_whole_answer(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    say(conv, LONG)
    assert ask(brain, conv, "the last bit").text == LAST
    assert ask(brain, conv, "say that again").text == LONG  # not just the last bit
    assert ask(brain, conv, "just the last bit again").text == LAST
    assert not claude.requests


def test_four_agains_in_a_row_are_four_whole_answers_not_a_growing_mess(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    say(conv, LONG)
    assert [ask(brain, conv, "say that again").text for _ in range(4)] == [LONG] * 4


def test_slower_says_the_same_words_more_slowly(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    say(conv, LONG)
    r = ask(brain, conv, "say that slower")
    assert r.text == LONG and r.slower
    assert not ask(brain, conv, "say that again").slower  # only that one time


def test_just_the_number_gives_the_number_only(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    say(conv, WEATHER)
    assert ask(brain, conv, "just the number").text == "8 °C"
    say(conv, "Nothing numeric here.")
    assert ask(brain, conv, "just the number").text == "There wasn't a number in that."


def test_an_error_is_repeated_once_and_then_only_in_one_line(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    say(conv, ERROR, intent="error")
    assert ask(brain, conv, "say that again").text == ERROR  # once, as it was
    second = ask(brain, conv, "say that again").text
    third = ask(brain, conv, "what did you say").text
    assert second == third and second != ERROR and len(second.split()) <= 14
    say(conv, "Playing Halo by Beyonce on Spotify.")  # a new answer starts afresh
    assert ask(brain, conv, "again").text == "Playing Halo by Beyonce on Spotify."


def test_nothing_said_yet(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    assert ask(brain, conv, "say that again").text == "I haven't said anything yet."
    assert ask(brain, conv, "slower").text == "I haven't said anything yet."


# ---------- saying it slower ----------
def test_a_slower_reply_asks_the_voice_for_a_slower_speed(settings):
    settings.update({"voice_speed": 1.0})
    assert tts.voice_speed(settings) == 1.0
    token = tts.SPEED_FACTOR.set(tts.SLOWER)
    try:
        assert tts.voice_speed(settings) == pytest.approx(0.8)
        settings.update({"voice_speed": 0.75})
        assert tts.voice_speed(settings) == 0.7  # never below what the voice can do
    finally:
        tts.SPEED_FACTOR.reset(token)
    assert tts.voice_speed(settings) == 0.75


def test_the_slower_speed_has_its_own_recording(settings):
    from buddy.tts import TTSRouter as TTS
    t = TTS(settings)
    normal = t._cache_path("hello", "piper")
    token = tts.SPEED_FACTOR.set(tts.SLOWER)
    try:
        assert t._cache_path("hello", "piper") != normal
    finally:
        tts.SPEED_FACTOR.reset(token)
    assert t._cache_path("hello", "piper") == normal


def test_a_slower_request_is_spoken_slower_end_to_end_and_only_that_once(settings):
    import numpy as np
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "Hey buddy, say that slower")
    speeds = []

    async def speak(text, then_listen=False):
        spoken.append(text)
        speeds.append(tts.SPEED_FACTOR.get())
    s.speak = speak
    hub.conv.add("assistant", LONG)
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5, silent="wake"))
    assert spoken == [LONG] and speeds == [tts.SLOWER]
    assert tts.SPEED_FACTOR.get() == 1.0  # and the next thing said is at the usual speed
    assert hub.conv.last_reply == LONG  # "again" afterwards is still the whole answer
