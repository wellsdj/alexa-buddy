"""Stage 4: short, plain commands are instant; anything with more to it goes to Claude, with a switch back."""
import asyncio
import json

import pytest

from buddy import intents
from buddy.brain import Conversation
from buddy.config import Settings
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_conversation import make_brain

run = asyncio.run


@pytest.mark.parametrize("said", [
    "set a timer for ten minutes", "volume up", "what's the time", "what's the weather tomorrow", "skip",
    "play my somewhere playlist", "remind me to take the bins out and feed the cat at 7", "Hey buddy, set an alarm for 7",
])
def test_plain_things_are_instant(said):
    assert intents.plain(said), said


@pytest.mark.parametrize("said", [
    "No, I don't want you to set an alarm, I want you to tell me the weather at eight",
    "set a timer for ten minutes and play some music", "Set an alarm for 7. What's it like outside then?",
    "do not tell me the weather now but wake me at 8",
])
def test_anything_with_more_to_it_is_not(said):
    assert not intents.plain(said), said
    assert intents.instant("stop", said)  # stopping never waits


def test_two_things_at_once_go_to_claude_which_uses_both(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_tool("set_timer", {"seconds": 600}), claude_tool("set_timer", {"seconds": 60}))]
    r = run(brain.handle("set a timer for ten minutes and remind me in one minute as well", Conversation()))
    assert len(claude.requests) == 1 and len(brain.alarms.list()) == 2 and r.intent == "llm_tools"


def test_the_old_way_is_one_setting_away(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    said = "set a timer for ten minutes if you can"
    claude.script = [claude_message(claude_text("Okay."))]
    assert run(brain.handle(said, Conversation())).text == "Okay." and len(claude.requests) == 1
    settings.update({"one_brain": False})
    assert run(brain.handle(said, Conversation())).intent == "timer" and len(claude.requests) == 1


@pytest.mark.parametrize("saved, now", [(800, 600), (1100, 1100), (500, 500)])
def test_the_old_default_pause_comes_down_once(tmp_path, saved, now):
    (tmp_path / "settings.json").write_text(json.dumps({"settings_version": 3, "end_of_speech_ms": saved}))
    assert Settings(tmp_path)["end_of_speech_ms"] == now


def test_a_question_alongside_an_action_still_gets_answered(settings, apis, claude):
    """The confirmation used to be the whole reply: "do I have any alarms, and if not set one" never got a yes/no."""
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_tool("set_alarm", {"time": "07:00"})),
                     claude_message(claude_text("You had none, so I've set one for seven."))]
    r = run(brain.handle("can you tell me if I have any alarms on, and if not set one for seven", Conversation()))
    assert r.text == "You had none, so I've set one for seven." and len(claude.requests) == 2
