"""1.4: "check yourself", and the morning / evening rundown. Both come from data Buddy already has: no Claude."""
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from buddy import health, intents, moments
from buddy.brain import Conversation
from tests.test_claude import make_brain

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=ZoneInfo("Europe/London"))
GOOD = dict(claude={"key": True, "paused_for": 0, "last_error": ""}, groq={"key": True, "ready": True},
            eleven={"status": 200, "limit": 30000, "used": 2000}, desk_units=1, disk_free_gb=100.0, internet=True)


def test_everything_fine_is_one_short_line():
    said = health.spoken(health.check(**GOOD))
    assert said.startswith("All good") and "Claude" in said and "the voice" in said


def test_only_problems_are_detailed_and_credit_is_named_plainly():
    f = health.check(**{**GOOD, "claude": {"key": True, "paused_for": 0, "last_error": "Your credit balance is too low"},
                        "desk_units": 0})
    said = health.spoken(f)
    assert "credit has run out" in said and "desk unit isn't connected" in said and "Fine:" in said and "Groq" in said.split("Fine:")[1]


@pytest.mark.parametrize("change,words", [
    ({"internet": False}, "can't reach the internet"),
    ({"claude": {"key": False}}, "no Claude key"),
    ({"eleven": {"status": 401, "limit": None, "used": None}}, "won't accept the key"),
    ({"eleven": {"status": 200, "limit": 1000, "used": 1000}}, "used up"),
    ({"eleven": {"status": 200, "limit": 1000, "used": 950}}, "50 voice characters"),
    ({"disk_free_gb": 2.0}, "2.0 GB free"),
    ({"groq": {"key": True, "ready": False}}, "Groq helper isn't answering"),
])
def test_each_problem_is_named(change, words):
    assert words in health.spoken(health.check(**{**GOOD, **change}))


def test_a_missing_groq_key_is_not_a_problem():
    assert all(f.ok for f in health.check(**{**GOOD, "groq": {"key": False, "ready": False}}) if f.name == "Groq")


def test_the_morning_rundown_is_short_and_leaves_out_empty_parts():
    said = moments.build("morning", weather="Cloudy, 8 degrees.", alarms=["wake up at 7"], homework=["maths", "French"],
                         changed="I've been updated to version 1.4.", name="Wells")
    assert said == ("Morning, Wells. Cloudy, 8 degrees. Today: wake up at 7. Homework due: maths and French. "
                    "I've been updated to version 1.4.")
    assert moments.build("evening", homework=["maths"]) == "Evening. For tomorrow: maths."
    assert moments.build("morning") == ""


def test_credits_running_low_silences_only_the_unprompted_moment():
    assert moments.voice_ok(30000, 2000) and moments.voice_ok(None, None) and moments.voice_ok(1000, 750)
    assert not moments.voice_ok(1000, 751) and not moments.voice_ok(30000, 29000)


@pytest.mark.parametrize("text,name", [("check yourself", "health"), ("are you ok", "health"), ("run a health check", "health"),
                                       ("is everything working", "health"), ("what's on today", "moment"),
                                       ("give me the rundown", "moment"), ("evening rundown", "moment"), ("what's on tomorrow", "moment")])
def test_the_phrases(text, name):
    i = intents.match(text, NOW)
    assert i is not None and i.name == name


@pytest.mark.parametrize("text", ["how are you", "i'm ok", "check the weather", "what's the day today", "are you listening"])
def test_ordinary_chat_is_left_alone(text):
    i = intents.match(text, NOW)
    assert i is None or i.name not in ("health", "moment")


def test_saying_it_answers_without_claude(settings, apis, claude):
    brain = make_brain(settings, apis, claude)

    async def hc():
        return "All good: Claude, the voice are fine."

    async def mo(kind):
        return f"{kind} rundown"
    brain.health_fn, brain.moment_fn = hc, mo
    r = asyncio.run(brain.handle("check yourself", Conversation()))
    assert r.text.startswith("All good") and not claude.requests
    assert asyncio.run(brain.handle("evening rundown", Conversation())).text == "evening rundown"


def test_nothing_to_say_is_still_an_answer_when_asked(settings, apis, claude):
    brain = make_brain(settings, apis, claude)

    async def mo(kind):
        return ""
    brain.moment_fn = mo
    assert "Nothing much" in asyncio.run(brain.handle("give me the rundown", Conversation())).text
