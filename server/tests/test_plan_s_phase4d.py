"""Plan S phase 4d: the rules still decide and do; Groq may vary the words of a simple confirmation, but never the facts."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from buddy import reword


def run(c):
    return asyncio.run(c)


def groq_says(text, delay=0.0, ready=True):
    async def small(system, prompt, max_tokens=80):
        await asyncio.sleep(delay)
        if isinstance(text, Exception):
            raise text
        small.prompts.append(prompt)
        return text
    small.prompts = []
    return SimpleNamespace(ready=lambda: ready, small=small)


def test_the_facts_helper_sees_numbers_times_days_and_names():
    assert reword.facts("alarm for 7:30 AM tomorrow") >= {"7:30", "am", "tomorrow"}
    assert reword.facts("Okay, texting Sam now.") == {"sam"}
    assert "10" in reword.facts("Timer set for 10 minutes.")


@pytest.mark.parametrize("original, new, ok", [
    ("Done, alarm's set for 7 AM.", "Sorted, you're all set for 7 AM.", True),
    ("Done, alarm's set for 7 AM.", "Sorted, you're all set for 8 AM.", False),         # a changed number
    ("Done, alarm's set for 7 AM.", "Sorted, you're all set for the morning.", False),   # a dropped number
    ("Done, alarm's set for 7 AM.", "Sorted, 7 AM, and again at 9 AM.", False),          # an invented one
    ("Alarm set for Friday at 7.", "You're sorted for Saturday at 7.", False),           # a changed day
    ("Alarm set for Friday at 7.", "Right, Friday at 7 it is.", True),
    ("Okay, calling Sam now.".replace("calling", "texting"), "Sure, texting Dave now.", False),  # a changed name
    ("Okay, texting Sam now.", "Sure thing, texting Sam.", True),
    ("Timer set for ten minutes.", "Ten minutes, on it.", True),
    ("Timer set for ten minutes.", "Twenty minutes, on it.", False),
])
def test_the_facts_must_all_survive_and_none_be_added(original, new, ok):
    assert reword.keeps_the_facts(original, new) is ok


def test_a_good_rewording_is_used(settings):
    g = groq_says("Sorted, you're all set for 7 AM.")
    assert run(reword.light(g, settings, "wake me at seven", "Done, alarm's set for 7 AM.")) == "Sorted, you're all set for 7 AM."
    assert "wake me at seven" in g.small.prompts[0]


@pytest.mark.parametrize("answer", ["Sorted, 8 AM it is.", "", "**Done** at 7 AM", "Right, 7 AM.\nAnd anything else you like?",
                                    "Well that is a very long way of saying the alarm has been set for 7 AM, as you asked me to."])
def test_a_bad_rewording_is_ignored(settings, answer):
    assert run(reword.light(groq_says(answer), settings, "x", "Done, alarm's set for 7 AM.")) == "Done, alarm's set for 7 AM."


def test_slow_broken_or_missing_groq_means_the_fixed_reply_and_no_wait(settings, monkeypatch):
    monkeypatch.setattr(reword, "REWORD_BUDGET_S", 0.05)
    original = "Done, alarm's set for 7 AM."
    assert run(reword.light(groq_says("Sorted, 7 AM.", delay=1.0), settings, "x", original)) == original
    assert run(reword.light(groq_says(RuntimeError("boom")), settings, "x", original)) == original
    assert run(reword.light(groq_says("Sorted, 7 AM.", ready=False), settings, "x", original)) == original
    assert run(reword.light(None, settings, "x", original)) == original
    settings.update({"reword_builtin": False})
    assert run(reword.light(groq_says("Sorted, 7 AM."), settings, "x", original)) == original


def test_only_simple_confirmations_are_ever_offered():
    for never in ("off", "stop", "repeat", "alarm_list", "music", "error", "llm", "weather", "help", "memory_list"):
        assert never not in reword.LIGHT


def test_through_the_brain_an_alarm_is_set_by_the_rules_and_said_in_new_words(settings, apis, claude):
    from tests.test_claude import make_brain
    from buddy.brain import Conversation
    brain = make_brain(settings, apis, claude)

    async def small(system, prompt, max_tokens=80):
        fixed = prompt.split('Reply to reword: "', 1)[1].rstrip('"')
        return fixed.replace("Alarm set for", "You're sorted for")  # new words, same facts
    brain.groq = SimpleNamespace(ready=lambda: True, small=small)
    reply = run(brain.handle("wake me up at 7 AM", Conversation(), {}))
    assert len(brain.alarms.list()) == 1  # the rules did it
    assert reply.intent == "alarm" and reply.text.startswith("You're sorted for 7 AM")


def test_a_groq_that_changes_the_time_is_never_heard(settings, apis, claude):
    from tests.test_claude import make_brain
    from buddy.brain import Conversation
    brain = make_brain(settings, apis, claude)

    async def small(system, prompt, max_tokens=80):
        return "Sorted, you're up at 9 AM."
    brain.groq = SimpleNamespace(ready=lambda: True, small=small)
    reply = run(brain.handle("wake me up at 7 AM", Conversation(), {}))
    assert reply.text.startswith("Alarm set for 7 AM")
