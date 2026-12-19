"""Quick answers worded by a program (no Claude call), and chats that fold up when they get long by size too."""
import asyncio

import pytest

from buddy import templates
from buddy.brain import COMPACT_AT, COMPACT_CHARS, Conversation
from tests.test_claude import make_brain


def test_facts_are_always_in_exactly():
    for _ in range(40):
        assert "4:30 PM" in templates.say("time", time="4:30 PM")
        assert "Saturday the 19th of December" in templates.say("date", date="Saturday the 19th of December")


def test_never_the_same_wording_twice_in_a_row():
    outs = [templates.say("time", time="9 AM") for _ in range(60)]
    assert all(a != b for a, b in zip(outs, outs[1:]))
    assert len(set(outs)) > 2


def test_asking_the_time_costs_no_claude_call(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    reply = asyncio.run(brain.handle("what time is it", Conversation()))
    assert reply.text.endswith(".") and ":" in reply.text or "AM" in reply.text or "PM" in reply.text
    assert not claude.requests


def test_short_chats_are_left_alone_and_long_ones_fold():
    c = Conversation()
    for i in range(10):
        c.add("user", "hi")
    assert not c.too_long()
    for i in range(COMPACT_AT + 1):
        c.add("user", "hi")
    assert c.too_long()


def test_a_few_huge_answers_also_trigger_folding():
    c = Conversation()
    for i in range(12):
        c.add("assistant", "word " * (COMPACT_CHARS // 10))
    assert len(c.history) < COMPACT_AT and c.too_long()
