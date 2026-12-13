"""Buddy remembers past chats, sees all of its memories, and keeps the check-up page."""
import asyncio
from datetime import datetime

from buddy import chats, intents
from buddy.brain import Conversation
from buddy.checkup import Checkup
from buddy.memory import MemoryStore


def test_every_chat_is_saved_and_can_be_searched(tmp_path):
    conv = Conversation(path=tmp_path / "conversation.json")
    conv.add("user", "My cousin Zed is bringing a kayak on Friday.")
    conv.add("assistant", "Nice, a kayak.")
    conv.end("")  # the conversation is over, the lines are not lost
    found = chats.search(tmp_path / "chats.jsonl", "what was coming with the kayak")
    assert "Zed is bringing a kayak" in found and found.startswith("Chat on ")
    assert chats.search(tmp_path / "chats.jsonl", "submarine") == "No chat about that is saved."


def test_old_chats_are_separate_and_findable_by_day(tmp_path):
    log, now = tmp_path / "chats.jsonl", datetime(2026, 12, 13, 18, 0)
    chats.add(log, "user", "talking about volcanoes", t=datetime(2026, 12, 12, 9, 0).timestamp())
    chats.add(log, "user", "talking about penguins", t=datetime(2026, 12, 13, 9, 0).timestamp())
    assert "volcanoes" in chats.search(log, day="yesterday", now=now)
    assert "penguins" not in chats.search(log, day="yesterday", now=now)


def test_all_the_memories_are_shown(tmp_path):
    """Half were cut off: 3,400 characters of memories and only 1,800 shown, so Buddy seemed to forget."""
    store = MemoryStore(tmp_path / "memory.json")
    for i in range(30):
        store.add(f"Fact number {i} is that thing{i} lives in place{i} with friend{i} and other{i} " + "x" * 80)
    shown = store.render_for_prompt()
    assert "Fact number 0 " in shown and "Fact number 29 " in shown


def test_the_check_up_keeps_your_notes_and_adds_a_daily_check(settings):
    page = Checkup(settings)
    page.add_note("the music stops too much")
    for _ in range(12):
        page.count("nothing_heard", {}, datetime(2026, 12, 13, 12, 0))
    page.count("board_limits", {"warnings": [{"what": "main loop stalled"}]}, datetime(2026, 12, 13, 12, 0))
    evening = datetime(2026, 12, 13, 21, 5)
    page.tick(evening)
    page.tick(evening)
    text = page.path.read_text()
    assert page.notes()[0].startswith("the music stops too much")
    assert text.count("### Sunday 13 December 2026") == 1
    assert "couldn't make out" in text and "main loop stalled" in text
    page.add_note("another thing")
    assert "### Sunday 13 December 2026" in page.path.read_text() and len(page.notes()) == 2


def test_words_for_new_chat_and_the_check_up():
    def m(t):
        it = intents.match(t, datetime.now())
        return it and (it.name, it.args)
    assert m("new chat")[0] == "new_chat" and m("fresh start")[0] == "new_chat"
    assert m("add to the check-up: the lights are too bright") == (
        "checkup", {"action": "add", "note": "the lights are too bright"})
    assert m("what needs work") == ("checkup", {"action": "read"})
    assert m("play it again") is None or m("play it again")[0] != "new_chat"
