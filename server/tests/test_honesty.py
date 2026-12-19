"""Buddy must not say it saved, set, cancelled or sent something unless a tool really did it."""
import asyncio

import pytest

from buddy import honesty
from buddy.brain import Conversation
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_claude import make_brain


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("reply, log, asked, expect", [
    ("Done, I've added that to the check-up.", [], "pop that on my list please", "saved that"),
    ("Done, I've added that to the check-up.", ["checkup({}) -> Added to the check-up."], "add it", None),
    ("Alarm's set for seven.", [], "wake me at seven", "set that up"),
    ("Alarm's set for seven.", ["set_alarm({}) -> error: bad time"], "wake me at seven", "set that up"),
    ("Alarm's set for seven.", ["set_alarm({}) -> set"], "wake me at seven", None),
    ("I've cancelled it.", [], "cancel the alarm", "removed that"),
    ("I've emailed them.", [], "email dad", None),                          # sending has its own older check
    ("I've put it on.", [], "play the epic one", None),                    # music, not something to save
    ("Yes, I saved that earlier.", [], "did you save that", None),          # about the past
    ("I've saved that.", [], "did I tell you about my cat?", None),         # answering a question
    ("I've cleared that up for you.", [], "what did you mean", None),
    ("Lovely, it's dry all day.", [], "weather please", None),
])
def test_claims_are_checked_against_what_really_ran(reply, log, asked, expect):
    assert honesty.unbacked_claim(reply, log, asked) == expect


def test_a_false_claim_is_asked_about_once_then_done_properly(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("Got it, I've saved that.")),
                     claude_message(claude_tool("remember", {"text": "Wells takes oat milk in his tea"}))]
    reply = run(brain.handle("my tea is always with oat milk, keep that in mind", Conversation()))
    assert len(claude.requests) == 2
    nudge = claude.requests[1]["messages"][-1]
    assert nudge["role"] == "user" and "no tool ran" in nudge["content"]
    assert any("oat milk" in m.text for m in brain.memory.list()) and "remember" in reply.text.lower()


def test_still_claiming_it_gets_replaced_by_the_truth(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("Got it, I've saved that.")),
                     claude_message(claude_text("Yes, all saved now."))]
    reply = run(brain.handle("my tea is always with oat milk, keep that in mind", Conversation()))
    assert reply.text == honesty.FALLBACK and not brain.memory.list()


def test_an_honest_reply_is_left_alone(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("Reviews are decent, so worth a watch."))]
    reply = run(brain.handle("is the new film any good, do you reckon", Conversation()))
    assert reply.text == "Reviews are decent, so worth a watch." and len(claude.requests) == 1
