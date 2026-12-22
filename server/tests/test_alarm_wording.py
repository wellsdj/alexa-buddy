"""Buddy sets alarms itself, so it must never say one "was never set" (check-up, 16 Dec)."""
import asyncio

from buddy import brain as brain_mod
from buddy.brain import Conversation
from tests.fakes import claude_message, claude_text
from tests.test_claude import make_brain


def test_the_prompt_says_alarms_are_buddys_own_and_gone_ones_are_gone(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    static, dynamic = asyncio.run(brain.system_parts())
    text = static + dynamic
    assert "Never say an alarm \"was never set\"" in text
    assert "To change one: change_alarm" in text  # (it keeps the sound and the rest; "cancel, set anew" lost them)


def test_an_empty_alarm_list_explains_why_it_may_be_empty(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    out = brain._list_alarms_spoken()
    assert "already went off" in out
