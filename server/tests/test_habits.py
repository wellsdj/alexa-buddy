"""1.5: ask Buddy the same thing three times and it offers to save it as a skill, once."""
import asyncio

from buddy.brain import Conversation
from buddy.habits import Habits, key, skill_name
from tests.test_claude import make_brain, claude_message, claude_text


def run(c):
    return asyncio.run(c)


def test_similar_requests_share_a_key_and_third_time_offers_once(tmp_path):
    h = Habits(tmp_path)
    assert key("what's a good bedtime story") == key("tell me a good bedtime story please")
    assert h.see("tell me a good bedtime story") is None and h.see("a good bedtime story please") is None
    offer = h.see("what's a good bedtime story")
    assert offer and offer["count"] == 3
    assert h.see("a good bedtime story") is None            # asked once only
    assert Habits(tmp_path).data[key("bedtime story good")]["state"] == "asked"


def test_one_word_and_tiny_requests_never_count(tmp_path):
    h = Habits(tmp_path)
    for _ in range(5):
        assert h.see("okay thanks") is None and h.see("hello") is None


def test_the_offer_is_said_later_and_yes_saves_a_skill(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    said = []

    async def later(text, listen):
        said.append((text, listen))
    brain.say_later = later
    claude.script = [claude_message(claude_text("Once upon a time.")) for _ in range(3)]

    async def go():
        conv = Conversation()
        for _ in range(3):
            conv.pending = None
            await brain.handle("tell me a long space story about dragons", conv)
        await asyncio.sleep(0)
        assert said and "third time" in said[0][0] and said[0][1] is True
        assert conv.pending["intent"] == "habit_skill"
        r = await brain.handle("yes please", conv)
        assert r.text.startswith("Saved as") and conv.pending is None
    run(go())
    assert brain.skillbook.find(skill_name("tell me a long space story about dragons"))


def test_no_is_remembered_and_never_asked_again(settings, apis, claude):
    brain = make_brain(settings, apis, claude)

    async def later(text, listen):
        pass
    brain.say_later = later
    claude.script = [claude_message(claude_text("Ok.")) for _ in range(5)]

    async def go():
        conv = Conversation()
        for _ in range(3):
            conv.pending = None
            await brain.handle("explain quantum tunnelling simply", conv)
        await asyncio.sleep(0)
        assert conv.pending["intent"] == "habit_skill"
        assert "won't ask" in (await brain.handle("no thanks", conv)).text
        conv.pending = None
        await brain.handle("explain quantum tunnelling simply", conv)
        assert conv.pending is None
    run(go())
