"""Dec 2026: volume goes to 30, so the radio can be turned right down (less hiss). Over 20 Buddy asks first."""
from datetime import datetime

import numpy as np
import pytest

from buddy import intents
from buddy.brain import Conversation
from buddy.loudness import CEILING, Booster, boost
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_llm_brain import make_brain, run


def voice(level=2300, seconds=2.0):
    t = np.arange(int(16000 * seconds)) / 16000
    swell = 0.3 + 0.7 * np.abs(np.sin(2 * np.pi * 3 * t))
    return (np.sin(2 * np.pi * 220 * t) * swell * level).astype("<i2")


def rms(x):
    return float(np.sqrt(np.mean(np.asarray(x, float) ** 2)))


def test_up_to_ten_is_untouched_and_thirty_is_much_louder_without_crackling():
    x = voice()
    assert Booster().process(x.tobytes(), 10) == x.tobytes() and boost(10) == 1
    last = rms(x)
    for v in (15, 20, 25, 30):
        b = Booster()
        y = np.frombuffer(b"".join(b.process(x[i:i + 1600].tobytes(), v) for i in range(0, len(x), 1600)), "<i2")
        assert len(y) == len(x) and np.abs(y).max() <= CEILING and rms(y) > last * 1.2
        last = rms(y)
    assert last > rms(x) * 5
    loud = voice(30000)  # already full: held, not squared off
    y = np.frombuffer(Booster().process(loud.tobytes(), 30), "<i2")
    assert np.abs(y).max() <= CEILING and np.abs(np.diff(y)).max() < 2 * np.abs(np.diff(loud)).max()
    assert Booster().process(b"", 30) == b"" and len(Booster().process(b"\1\0" * 7, 30)) == 14


@pytest.mark.parametrize("said, level", [("set the volume to 30", 30), ("volume twenty five", 25), ("volume 99", 30),
                                         ("volume 12 out of 30", 12), ("full volume", 30), ("volume seven", 7)])
def test_hearing_the_number(said, level):
    assert intents.match(said, datetime.now()).args == {"level": level}


def test_the_danger_zone_asks_first(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    r = run(brain.handle("set the volume to 20", conv))
    assert r.text == "Volume 20." and r.actions == [{"type": "volume", "level": 20}]
    r = run(brain.handle("set the volume to 30", conv))
    assert "danger zone" in r.text and r.follow_up and not r.actions and settings["volume"] == 20
    r = run(brain.handle("no", conv))
    assert r.text == "Okay, staying at 20." and settings["volume"] == 20
    run(brain.handle("turn it up", conv))  # nudging over the line asks too
    r = run(brain.handle("yes I'm sure", conv))
    assert r.text == "Volume 22." and settings["volume"] == 22 and r.actions == [{"type": "volume", "level": 22}]
    r = run(brain.handle("volume 21", conv))  # coming down never asks
    assert r.text == "Volume 21."


@pytest.mark.parametrize("tool, args", [("set_volume", {"level": 28}),
                                        ("change_setting", {"name": "volume", "value": "28"})])
def test_claude_cant_skip_the_question(settings, apis, claude, tool, args):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    claude.script = [claude_message(claude_tool(tool, args)),
                     claude_message(claude_text("28 is in the danger zone. Are you sure?"))]
    r = run(brain.handle("crank yourself up to about twenty eight would you", conv))
    assert "danger zone" in r.text and settings["volume"] == 6 and not r.actions
    assert run(brain.handle("yes", conv)).text == "Volume 28." and settings["volume"] == 28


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
        assert "can't use Spotify any more" in system, fast
        claude.requests.clear()
