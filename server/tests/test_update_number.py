"""The version number: ask Buddy "what version number are you on?" and it says it, so you can check an update arrived."""
import re

import pytest

from buddy import version
from buddy.brain import Conversation
from tests.test_llm_brain import make_brain, run


def test_the_number_is_in_the_form_major_dot_minor():
    assert re.fullmatch(r"\d+\.\d+", version.UPDATE_NUMBER)
    assert version.spoken() == version.UPDATE_NUMBER.replace(".", " point ")


@pytest.mark.parametrize("line", [
    "What update are you on?", "what's your update number", "What is the update number?", "which update is this",
    "what version are you on", "Hey buddy, what's your version number?", "tell me your update number",
    "Um what update number are you on?", "Okay, what update version are you on?", "what version number are you",
    "which version are you running", "what version are you", "can you tell me your version number",
    "what version of Buddy are you on", "version number", "Um, what's your version number?",
])
def test_asked_out_loud_buddy_says_its_update_number_without_asking_claude(settings, apis, claude, line):
    brain = make_brain(settings, apis, claude)
    r = run(brain.handle(line, Conversation()))
    assert r.intent == "update_number" and r.text == f"My version number is {version.spoken()}."
    assert claude.requests == []


def test_other_questions_about_updates_are_not_taken_for_it(settings, apis, claude):
    from datetime import datetime
    from buddy.intents import match, strip_wake
    for line in ("Can you update my homework?", "What's the latest news update?", "Update the timetable please",
                 "What's the latest version of Python?", "What version of the song is best?", "Um, what's the weather?"):
        it = match(strip_wake(line), datetime(2026, 12, 15, 12, 0))
        assert not it or it.name != "update_number", line
