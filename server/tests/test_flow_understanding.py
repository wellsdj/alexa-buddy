"""The flow, part 4 (22 Dec 2026): a rule acts only when it's told to; something to work out goes to the smarter model."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime

import pytest

from buddy import intents
from buddy.brain import HARD, Conversation
from tests.fakes import claude_message, claude_text
from tests.test_claude import make_brain

NOW = datetime(2026, 12, 22, 8)


def rule(text):
    m = intents.match(text, NOW, {})
    return m.name if m and intents.instant(m.name, text) else ""


@pytest.mark.parametrize("said", [
    "did my alarm go off this morning", "my mate says 0.9 recurring is less than one, is he right", "who invented the alarm clock",
    "my dad's alarm went off at six", "does a shorter alarm wake you better", "is the weather in films fake",
    "what's the time difference with New York", "what's the weather like on Mars", "what's the date of the moon landing",
    "play me at chess", "how do I get to be a pilot", "why did my alarm not go off", "I woke up at seven today",
    "is seven too early for a run"])
def test_talking_about_it_isnt_asking_for_it(said):
    assert rule(said) == ""


@pytest.mark.parametrize("said,name", [
    ("set an alarm for 7", "alarm"), ("wake me up at half six", "alarm"), ("hey buddy, set an alarm", "alarm_needs_time"),
    ("set a timer for ten minutes", "timer"), ("remind me to feed the cat at 5pm", "reminder"), ("what time is it", "time"),
    ("what's the date", "date"), ("what's the weather tomorrow", "weather"), ("play some jazz", "music"), ("stop", "stop"),
    ("can you set an alarm for 7", "alarm")])
def test_plain_commands_are_still_instant(said, name):
    assert rule(said) == name


def test_no_alarm_is_set_by_a_question(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("No, they're exactly equal."))]
    r = asyncio.run(brain.handle("my mate says 0.9 recurring is less than one, is he right", Conversation()))
    assert r.text == "No, they're exactly equal." and not brain.alarms.list()


def test_something_to_work_out_goes_to_sonnet_and_so_does_what_follows(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    ask = lambda t: asyncio.run(brain.handle(t, conv))
    ask("tell me something nice about otters")
    ask("why do mirrors flip left and right but not up and down")
    ask("and lying down on my side then")
    assert [r["model"] for r in claude.requests] == ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-sonnet-5-5"]


@pytest.mark.parametrize("said", ["tell me a joke", "what's the capital of France", "how are you doing", "play some jazz"])
def test_everyday_questions_stay_quick(said):
    assert not HARD.search(said)
