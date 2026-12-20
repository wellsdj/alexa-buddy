"""Volume is 0-10 for everything Buddy plays, and saying it changed isn't changing it (Dec 2026)."""
from datetime import datetime

import pytest

from buddy import intents
from buddy.brain import Conversation
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_llm_brain import make_brain, run


@pytest.mark.parametrize("said, args", [("set the volume to 30", {"level": 10}), ("volume seven", {"level": 7}),
                                        ("volume 8 out of 10", {"level": 8}), ("full volume", {"level": 10}),
                                        ("the song is too loud", {"delta": -2}), ("it's way too quiet", {"delta": 2}),
                                        ("turn the music down a bit", {"delta": -2}),
                                        ("turn up the music please", {"delta": 2})])
def test_hearing_it(said, args):
    found = intents.match(said, datetime.now())
    assert found.name == "volume" and found.args == args


def test_ten_is_the_most(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    r = run(brain.handle("turn it up", Conversation()))
    assert r.actions == [{"type": "volume", "level": 8}] and settings["volume"] == 8
    r = run(brain.handle("volume 25", Conversation()))
    assert r.text == "Volume 10." and settings["volume"] == 10


def test_saying_it_was_turned_down_is_not_enough(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("I've turned that down for you.")),
                     claude_message(claude_tool("set_volume", {"level": 4}))]
    r = run(brain.handle("that noise is rather loud for this time of night", Conversation()))
    assert settings["volume"] == 4 and {"type": "volume", "level": 4} in r.actions


def test_buddy_is_told_to_work_out_misheard_words(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    for fast in (True, False):
        settings.update({"fast_haiku": fast})
        claude.script = [claude_message(claude_text("Okay."))]
        run(brain.handle("could you display the lockhart for me one more time", Conversation()))
        system = claude.requests[0]["system"]
        system = system if isinstance(system, str) else " ".join(b["text"] for b in system)
        system = " ".join(system.split())
        assert "lemon for seven" in system and "send, book, pay" in system, fast
        assert "Music comes from their Spotify" in system or "Music: their Spotify" in system, fast
        claude.requests.clear()
