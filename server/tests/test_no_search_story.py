"""Dec 2026: "I can't see that at first glance, let me search deeper" is the searching story, and they don't need it.
Buddy just gets on with it and says the answer."""
import pytest

from buddy import closers
from buddy.skills.base import WHILE_I
from buddy.speech import SpeechStream
from tests.test_credit_saving import answer


@pytest.mark.parametrize("said", [
    "I can't see that at first glance, let me search deeper.", "Let me search deeper.", "Let me dig a bit deeper.",
    "Hmm, let me have a proper look.", "I'll search for that.", "Let me look that up.", "Not finding it yet.",
    "I couldn't find that straight off.", "Let me check the web.", "Okay, let me try again.",
    "Let me have a quick look online."])
def test_searching_story_is_dropped(said):
    assert closers.is_narration(said)


@pytest.mark.parametrize("said", [
    "It's 12 degrees and sunny.", "Let me know if you want more.", "Playing Gravity on Spotify.",
    "I couldn't find Gravity on Spotify.", "I can't find it.", "Let me tell you a story about a dragon.",
    "The search for life on Mars has found nothing so far.", "Let's go with the jazz playlist."])
def test_real_answers_are_kept(said):
    assert not closers.is_narration(said)


def test_not_said_out_loud_while_streaming():
    spoken = answer(SpeechStream(None), "Let me dig a bit deeper. It opened in 1759, in Kew. Want the hours?")
    assert spoken[0].startswith("It opened in 1759") and not any("deeper" in s for s in spoken)


def test_not_in_a_written_answer_either_unless_its_all_there_is():
    assert closers.drop_narration("I can't see that at first glance. It's at 3 PM.") == "It's at 3 PM."
    assert closers.drop_narration("Let me look that up.") == "Let me look that up."  # never nothing at all


def test_buddys_own_retry_lines_tell_no_story():
    for line in WHILE_I["retry"]:
        assert not any(w in line.lower() for w in ("dig", "find", "straight off", "another way", "deeper"))
