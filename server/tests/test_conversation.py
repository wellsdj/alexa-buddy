"""Buddy's memory of the conversation, like a chat app (Dec 2026).

Before: it kept 8 lines, sent Claude 6, forgot everything after 10 quiet minutes or a restart, and didn't keep what
its tools did. So it asked "which day?" right after being told, forgot what a reminder was for by "yes, do that", and
didn't know it had already set one. Plus: the timetable shortcut grabbed "set a reminder on Friday...", the
follow-up check threw away "Yes." to its own question, and "Okay." got "[No reply: unknown voice]"."""
import asyncio
import json
import time

from buddy import brain as brain_mod
from buddy.brain import COMPACT_AT, CONVERSATION_IDLE_S, SEND_MESSAGES, Conversation
from buddy.listening import ContextJudge
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_llm_brain import make_brain, run


def chat(conv, n):
    for i in range(n):
        conv.add("user", f"question {i}")
        conv.add("assistant", f"answer {i}")


def sent_text(claude, i=-1):
    req = claude.requests[i]
    return json.dumps(req["messages"]) + json.dumps(req["system"])


def test_claude_sees_the_whole_recent_conversation(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    conv.add("user", "Can you check the tennis courts at Pensford?")
    conv.add("assistant", "Which day?")
    chat(conv, 12)  # 24 more lines: the old code had long forgotten the tennis by now
    run(brain.handle("what was I asking about at the start?", conv))
    assert "Pensford" in sent_text(claude)
    assert len(claude.requests[0]["messages"]) == 27  # all 26 earlier lines (up to SEND_MESSAGES) and the new one
    assert SEND_MESSAGES >= 40


def test_a_long_conversation_is_summarised_not_dropped(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    conv.add("user", "My Food Tech ingredients this week are flour and eggs")
    chat(conv, COMPACT_AT // 2)
    claude.script = [claude_message(claude_text("Wells said his Food Tech ingredients are flour and eggs."))]
    run(brain.compact(conv))
    assert "flour and eggs" in conv.summary and len(conv.history) <= COMPACT_AT
    claude.script = []
    run(brain.handle("what were my ingredients?", conv))
    assert "flour and eggs" in sent_text(claude)


def test_a_restart_doesnt_wipe_the_conversation(settings, tmp_path):
    path = tmp_path / "conversation.json"
    conv = Conversation(path=path)
    conv.add("user", "Set a reminder every Friday to check my Food Tech ingredients")
    conv.add("assistant", "What time on Fridays?")
    again = Conversation.load(path)  # what the hub does at start-up
    assert [m["content"] for m in again.history][-1] == "What time on Fridays?"
    assert again.last_reply == "What time on Fridays?"


def test_an_old_conversation_comes_back_only_as_a_summary(tmp_path):
    path = tmp_path / "conversation.json"
    conv = Conversation(path=path)
    conv.add("user", "hello")
    conv.end("Wells checked the tennis courts for today.")
    data = json.loads(path.read_text())
    data["last_active"] = time.time() - CONVERSATION_IDLE_S - 10
    path.write_text(json.dumps(data))
    again = Conversation.load(path)
    assert not again.history and "tennis" in again.earlier_text()


def test_earlier_conversations_reach_claude(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    conv.end("Wells asked about Pensford tennis courts for today; Buddy was signing in to check.")
    run(brain.handle("did you find the courts from earlier?", conv))
    assert "Pensford tennis courts" in sent_text(claude)


def test_what_its_tools_did_is_remembered(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    claude.script = [claude_message(claude_tool("set_reminder", {"text": "check Food Tech ingredients",
                                                                 "time": "05:00", "repeat": "fri"}))]
    run(brain.handle("I keep forgetting my food tech stuff, can you nudge me fridays at 5", conv))
    assert claude.requests  # it went to Claude, which used the tool
    note = conv.history[-1].get("note", "")
    assert "set_reminder" in note and "Food Tech" in note  # next turn knows it's already set (and when)


def test_time_gaps_are_shown(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    conv.add("user", "Check the courts")
    conv.history[-1]["t"] = time.time() - 20 * 60
    conv.add("assistant", "Done")
    conv.history[-1]["t"] = time.time() - 20 * 60
    run(brain.handle("any news?", conv))
    assert "minutes later" in sent_text(claude)


def test_a_reminder_request_isnt_taken_for_a_timetable_question(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    said = "Um can you set a reminder for every weekday on Friday um to say check if you have food tech ingredients?"
    assert brain._timetable_quick(said, Conversation()) is None
    assert brain._timetable_quick("what do I have for school today, or tomorrow, sorry", Conversation()) is None
    assert brain._timetable_quick("what have I got on monday", Conversation()) is not None  # still quick


def test_a_note_in_brackets_is_never_said(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("[No reply: the last line came from an unknown voice.]"))]
    r = run(brain.handle("Okay.", Conversation(last_reply="Want to hear it?")))
    assert r.text == ""


def test_any_answer_to_its_own_question_counts(settings):
    j = ContextJudge(settings)
    assert asyncio.run(j.is_reply("Yes.", "By the way, I've got Food Tech homework. Want to hear it?"))
    assert asyncio.run(j.is_reply("Die tomorrow.", "Which day?"))  # misheard, but still the answer


def test_a_short_word_keeps_the_speaker(settings):
    from buddy.hub import Hub
    hub = Hub(settings)
    hub.conv.add("user", "Set it for eight", speaker="wells")
    hub.conv.add("assistant", "8 AM or 8 PM?")
    assert hub._same_speaker() == "wells"


def test_job_questions_count_as_buddys_last_words():
    conv = Conversation()
    conv.add("assistant", "What's your LTA username?", "(said while doing a job online)")
    assert conv.last_reply == "What's your LTA username?"


def test_the_hub_keeps_the_conversation_on_disk(settings):
    from buddy.hub import Hub
    hub = Hub(settings)
    hub.conv.add("user", "hello there")
    assert Hub(settings).conv.history[-1]["content"] == "hello there"


def test_what_buddy_says_on_its_own_is_part_of_the_conversation(settings):
    """Dec 2026: after the morning briefing, "what were you saying?" got "I hadn't said anything important" and
    then "I didn't have anything planned to say": the briefing (like reminders) was spoken but never kept."""
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    briefing = "Good morning, Wells. It's 9:52 AM on Sunday. Right now in Richmond it's 9 degrees and overcast."
    asyncio.run(hub.announce(s, briefing))
    last = hub.conv.history[-1]
    assert last["role"] == "assistant" and last["content"].startswith("Good morning")
    assert spoken == [briefing]
    messages = hub.conv.recent_lines(6)
    assert "9 degrees" in " ".join(messages)  # (what the "is this for Buddy?" check sees too)


def test_ten_minutes_ago_is_not_just_now(settings, apis, claude):
    """Dec 2026: "do you know what I just said?" ten minutes later got "yes" and the line from ten minutes ago."""
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    conv.add("user", "My favourite colour is green")
    conv.add("assistant", "Nice, green it is.")
    for m in conv.history:
        m["t"] -= 600
    run(brain.handle("do you know what I just said?", conv))
    req = claude.requests[-1]
    system = json.dumps(req["system"])
    assert "about 10 minutes ago" in system and "Just now" in system
    assert "(about 10 minutes later) do you know what I just said?" in json.dumps(req["messages"])


def test_a_quick_follow_up_has_no_timing_note(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    conv.add("user", "My favourite colour is green")
    conv.add("assistant", "Nice, green it is.")
    run(brain.handle("do you know what I just said?", conv))
    assert "Timing:" not in json.dumps(claude.requests[-1]["system"])


def test_buddys_private_notes_are_never_said():
    """Dec 2026: an answer began "(Background note, not spoken: What I did for this: get_settings..." out loud."""
    from buddy.brain import speakable
    echoed = ("(Background note, not spoken: What I did for this: get_settings({}) -> Answer speed: last 3.4 s "
              "(goal 0.8 s). The slowest part is 'end-of-spee) Over my last three answers I averaged 3.4 seconds.")
    assert speakable(echoed) == "Over my last three answers I averaged 3.4 seconds."
    assert speakable("[[note, not spoken: I set a timer (id=ab12)]]\nSure, ten minutes it is.") == \
        "Sure, ten minutes it is."


def test_chat_and_commands_skip_the_fact_check():
    from buddy.brain import FACT_QUESTION
    for text in ("how tall is the eiffel tower", "Um, what's the capital of Peru", "is it true that bats are blind?"):
        assert FACT_QUESTION.search(text), text
    for text in ("Okay, say hello, my guy.", "One more time.", "check the speed again based on your last answers"):
        assert not FACT_QUESTION.search(text), text


def test_what_is_today_is_the_date_not_the_timetable(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    assert brain._timetable_quick("Anybody. Um, what is today?") is None
    assert brain._timetable_quick("what day is it") is None


def test_a_follow_up_to_the_timetable_isnt_researched(settings, apis, claude):
    """Dec 2026 bug: "what do I have on Monday?" was right, then "What in that order?" got "one sec", a web
    search and "I couldn't find solid information": the fact-checker never saw the timetable from the turn before."""
    settings.update({"fact_check": True})
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    conv.add("user", "do you know what I have on Monday?")
    conv.add("assistant", "On Monday you've got Maths, English, Food Tech and PE.",
             "I read this straight from their saved timetable, so it's right: stand by it.")
    claude.script = [claude_message(claude_text("Maths first, then English, Food Tech, and PE last."))]
    r = run(brain.handle("What in that order?", conv))
    assert r.text == "Maths first, then English, Food Tech, and PE last."
    assert len(claude.requests) == 1  # no fact-check, no web search, no Sonnet retry


def test_the_fact_checker_sees_the_conversation(settings, apis, claude):
    """When a check does run, the checker gets the same conversation (with Buddy's notes) as the main model."""
    settings.update({"fact_check": True})
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    conv.add("user", "what's the tallest mountain in Wales?")
    conv.add("assistant", "Snowdon, at 1,085 metres.", "My fact-checker confirmed this answer is correct.")
    claude.script = [claude_message(claude_text("It's in Snowdonia, in the north.")),
                     claude_message(claude_text('{"verdict": "correct", "why": "fine"}'))]
    r = run(brain.handle("Where is the mountain you just said, exactly, which region is it in please?", conv))
    assert r.text == "It's in Snowdonia, in the north."
    check = str(claude.requests[1]["messages"])
    assert "Snowdon, at 1,085 metres." in check and "fact-checker confirmed" in check
    assert "facts about the user's own life" in str(claude.requests[1]["system"])
