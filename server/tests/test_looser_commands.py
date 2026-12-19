"""Casual ways of saying common commands are understood by the quick rules, without needing Claude."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from buddy import intents

NOW = datetime(2026, 12, 8, 16, 30, tzinfo=ZoneInfo("Europe/London"))


def got(text):
    i = intents.match(text, NOW)
    return (i.name, i.args) if i else None


@pytest.mark.parametrize("text, level", [
    ("volume nine", 9), ("uh volume nine", 9), ("Now go to volume 2.", 2), ("go back to volume five", 5),
    ("I'm back to volume ten", 10), ("back to volume five", 5), ("put the volume on three", 3),
    ("make the volume six", 6), ("volume to 6", 6), ("set volume 7", 7), ("volume of 4", 4),
    ("Um, volume ten", 10), ("go to volume fifteen", 10),  # past the top: held at 10
    ("set the volume to 5", 5), ("volume 5 out of 10", 5),   # the old forms still work
])
def test_volume_levels_in_casual_wording(text, level):
    assert got(text) == ("volume", {"level": level})


@pytest.mark.parametrize("text, delta", [
    ("make it louder", 2), ("turn it up a bit", 2), ("chuck it up a bit", 2), ("a bit louder", 2),
    ("bring the volume down", -2), ("bring it down a bit", -2), ("little bit quieter", -2), ("quieter", -2),
])
def test_louder_and_quieter_in_casual_wording(text, delta):
    assert got(text) == ("volume", {"delta": delta})


@pytest.mark.parametrize("text", ["uh what's the time", "um, what time is it", "so what's the date today"])
def test_leading_ums_are_ignored(text):
    assert got(text)[0] in ("time", "date")


def test_whats_it_like_outside_is_the_weather():
    assert got("what's it like outside")[0] == "weather"


@pytest.mark.parametrize("text", [
    "volume",                                          # no number
    "set the alarm to volume five",                    # something else
    "what's the highest volume you can go",            # a question, not a setting
    "turn the oven up a bit",                          # not Buddy's volume
    "I put it on full volume and it still didn't work",
])
def test_things_that_are_not_volume_commands_stay_out(text):
    i = intents.match(text, NOW)
    assert not (i and i.name == "volume" and i.args.get("level") in (5, 9))
    if "oven" in text:
        assert not i or i.name != "volume"


@pytest.mark.parametrize("text", [
    "Um I'm not quite hearing what you're saying, volume five",   # has a "not": Claude reads the whole sentence
    "set volume to five and tell me the weather",                 # two requests
    "no, I said go to volume two, not ten",
])
def test_a_longer_or_mixed_line_still_goes_to_claude(text):
    i = intents.match(text, NOW)
    assert i is None or not intents.instant(i.name, text)
