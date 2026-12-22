"""What he asked for is never lost to a distraction, and it never nags (the intelligence phase, 22 Dec 2026)."""
from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from buddy import closers, intents, wanted
from buddy.brain import Conversation, Reply
from buddy.speech import SpeechStream
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_benchmark_fixes import soft
from tests.test_claude import make_brain

run = asyncio.run


@pytest.mark.parametrize("line, kind", [
    ("Wake me up early tomorrow", "alarm"), ("I need you to remind me about something in the morning", "reminder"),
    ("Can you set a timer", "timer"), ("Play that song from the film", "music"), ("Put some jazz on", "music"),
    ("Can you text my sister", "message"), ("Add something to the shopping list", "list"), ("Can you book a court for me", "booking"),
    ("Look up train times for me", "search"), ("um so can you like play something loud", "music"),
    ("What's a good alarm sound?", ""), ("Did my alarm go off?", ""), ("My mate says that song is terrible", ""),
    ("Eight o'clock, ring the dentist", ""), ("I got a message from my mate", ""), ("What's the capital of Peru?", ""), ("Seven", ""),
])
def test_only_a_task_counts(line, kind):
    assert wanted.kind_of(line) == kind


def asked(what="Wake me up tomorrow", question="What time shall I set it for?"):
    w = wanted.Wanted()
    w.after(what, question, "llm", {"llm"})
    return w


def test_a_distraction_doesnt_lose_the_alarm():
    w = asked()
    w.after("What's the capital of Peru?", "Lima.", "llm", {"llm"})
    want = w.due("What's the capital of Peru?", "Lima.", "llm")
    assert want and "alarm" in w.line(want) and w.line(want).endswith("What time shall I set it for?")
    assert "Wake me up tomorrow" in w.context()


def test_done_is_done():
    w = asked()
    w.after("Seven", "Alarm set for 7 AM tomorrow.", "llm_tools", {"set_alarm", "llm_tools"})
    assert not w.open and not w.context()
    w = asked("Play that song from the film", "Which film?")
    w.after("The one with the boat", "Playing My Heart Will Go On.", "llm_tools", {"music"})
    assert not w.open


def test_another_tool_doesnt_count_as_doing_it():
    w = asked()
    w.after("Turn it up", "Volume 7.", "volume", {"volume", "set_volume"})
    assert w.due("Turn it up", "Volume 7.", "volume")


def test_a_draft_waiting_for_a_yes_isnt_done_yet():
    w = wanted.Wanted()
    draft = {"intent": "send", "to": "Sam"}
    w.after("Can you text Sam that I'm late", "To Sam: I'm late. Is that right?", "llm_tools",
            {"contact_someone"}, draft)
    assert w.open and w.open[0].pending is draft  # the very same draft comes back with the question


@pytest.mark.parametrize("line", ["Never mind", "Forget it", "Actually don't bother", "Doesn't matter", "I don't want it any more, leave it"])
def test_never_mind_ends_it(line):
    w = asked()
    w.after(line, "No problem.", "llm", {"llm"})
    assert not w.open


def test_it_never_nags():
    w = asked()
    for n in range(5):
        want = w.due("something else", "Lima.", "llm")
        assert bool(want) == (n < wanted.TIMES)
        if want:
            w.line(want)
            assert w.due("something else", "Lima.", "llm") is None  # not again straight away
            want.back_at -= 120
    assert w.open  # still there if he asks


def test_it_waits_for_a_good_moment():
    w = asked()
    assert not w.due("hold on a sec", "No rush.", "llm")
    assert not w.due("off", "", "off")
    assert not w.due("thanks", "Any time.", "thanks")
    assert not w.due("which one", "Do you mean the red one?", "llm")  # Buddy is asking something already
    w.open[0].t -= wanted.KEEP_S + 1
    assert not w.due("something else", "Lima.", "llm") and not w.context()


def test_the_newest_question_is_the_one_that_comes_back():
    w = asked("Remind me about something", "What about, and when?")
    w.after("The dentist", "What time?", "llm", {"llm"})
    assert len(w.open) == 1 and w.open[0].asked == "What time?" and w.open[0].said == "Remind me about something"


def test_a_chat_question_from_buddy_is_not_a_task():
    w = wanted.Wanted()
    w.after("I'm bored", "What do you feel like doing?", "llm", {"llm"})
    assert not w.open


def test_cut_off_before_it_was_done():
    w = wanted.Wanted()
    w.cut_off("Play some Fleetwood Mac", set())
    want = w.due("What day is it?", "Tuesday.", "llm")
    assert w.line(want) == 'Before that, you said: "Play some Fleetwood Mac". Still want it?'
    w = wanted.Wanted()
    w.cut_off("Play some Fleetwood Mac", {"music"})  # it had already been done
    w.cut_off("What's the capital of Peru?", set())
    assert not w.open


def test_claude_hears_about_it_only_when_something_is_open(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    claude.script = [claude_message(b) for b in (
        claude_text("What time shall I set it for?"), claude_text("Lima."), claude_tool("set_alarm", {"time": "07:00"}), claude_text("Paris."))]
    run(brain.handle("Can you wake me up tomorrow, but like properly early", conv))
    assert "not done yet" not in str(claude.requests[0]["messages"])
    run(brain.handle("Oh hang about, what's the capital city of Peru again", conv))
    assert "not done yet" in str(claude.requests[1]["messages"][-1])
    run(brain.handle("okay so do it for seven like I said", conv))
    assert not brain.wanted.open and brain.alarms.list()
    run(brain.handle("and what is the capital city of France then", conv))
    assert "not done yet" not in str(claude.requests[-1]["messages"][-1])


def test_a_yes_does_what_was_cut_off(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    claude.script = [claude_message(claude_tool("set_timer", {"seconds": 300}))]
    conv.pending = {"intent": "wanted", "text": "Can you set me a timer for five minutes"}
    run(brain.handle("yes please", conv))
    assert [a.kind for a in brain.alarms.list()] == ["timer"]


def turn(hub, s, text, reply):
    """One whole turn through the hub with this answer, then a moment for anything said afterwards."""
    async def handle(t, conv, ctx=None):
        conv.add("user", t)
        conv.add("assistant", reply.text)
        hub.brain.wanted.after(t, reply.text, reply.intent, {reply.intent})
        return reply

    async def go():
        hub.brain.handle = handle
        hub.settings.update({"stream_replies": False})
        await hub.respond(s, text)
        await asyncio.sleep(1.0)
    run(go())


def test_said_straight_after_the_other_answer(settings):
    hub, s, ws, spoken = soft(settings, "x")
    turn(hub, s, "Wake me up tomorrow", Reply("What time?", intent="llm", follow_up=True))
    n = len(spoken)
    s.state = "idle"
    turn(hub, s, "What's the capital of Peru?", Reply("Lima.", intent="llm"))
    later = " ".join(str(x) for x in spoken[n:])
    assert "Lima" in later and "that alarm. What time?" in later


def test_a_stranger_or_music_doesnt_bring_it_back(settings):
    hub, s, ws, spoken = soft(settings, "x")
    turn(hub, s, "Wake me up tomorrow", Reply("What time?", intent="llm", follow_up=True))
    s.state, n = "idle", len(spoken)
    s.speaker = {"name": "unknown voice"}
    turn(hub, s, "What's the capital of Peru?", Reply("Lima.", intent="llm"))
    assert "that alarm" not in " ".join(str(x) for x in spoken[n:])


# ---------- quiet means quiet ----------
@pytest.mark.parametrize("reply", [
    "That sounds like it was meant for someone else, so I'll stay out of it.",
    "That came through garbled, and I don't think it was meant for me. I'll stay quiet unless you ask me something directly.",
    "I'm not sure who that was for, so I'll stay quiet unless Sam speaks to me.",
    "That's an unknown voice chatting away to someone else, not to me, so I'll stay quiet.",
])
def test_i_wont_answer_that_is_never_said(reply):
    assert closers.stays_out(reply, "and then we went over to the shops")
    assert not closers.stays_out(reply, "Hey buddy, why did you answer that?")
    speech = SpeechStream(None)
    speech.heard = "and then we went over to the shops"
    speech.feed(reply)
    speech.end()
    assert not speech.text and speech.queue.qsize() == 1


@pytest.mark.parametrize("reply", ["That's not for me to say.", "Lima is the capital of Peru.", "Whales sing to each other.",
                                   "I'll keep the volume at five."])
def test_real_answers_are_still_said(reply):
    assert not closers.stays_out(reply, "tell me something")


def test_a_name_he_cant_think_of_isnt_a_song():
    assert not intents.told_to("music", "Play something by um what's her name") and intents.told_to("music", "Play something by Adele")
    assert wanted.kind_of("Play something by um what's her name") == "music"  # so it's still wanted while Buddy asks who


def test_never_mind_is_instant_and_ends_it(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    r = run(brain.handle("Can you set an alarm for me?", conv))
    assert r.text.endswith("?") and brain.wanted.open
    r = run(brain.handle("Actually, never mind.", conv))
    assert r.intent == "never_mind" and not brain.wanted.open and not claude.requests and not brain.alarms.list()


# ---------- what the hard test found (22 Dec 2026) ----------
def test_hang_on_in_front_of_a_question_isnt_wait():
    w = asked()
    assert w.due("Hang on, what's the capital of Norway?", "Oslo.", "llm")
    assert not asked().due("Hang on a sec", "No rush.", "llm")


def test_a_question_that_isnt_the_last_sentence_still_leaves_it_open():
    w = wanted.Wanted()
    w.after("Play something by um what's her name", "Who's the singer? Give me a hint and I'll find her.", "llm", {"llm"})
    assert w.open and w.open[0].asked == "Who's the singer?"


def test_the_answer_to_an_open_task_is_never_room_talk(settings):
    hub, s, ws, spoken = soft(settings, "x")
    hub.conv.last_reply = "Oslo."
    assert hub._chatter("Quarter past seven", "after")  # nothing asked for: the room talking, as before
    hub.brain.wanted.after("Wake me up tomorrow", "What time?", "llm", {"llm"})
    assert not hub._chatter("Quarter past seven", "after") and hub._start_judge("Quarter past seven", True) is None
    assert hub._chatter("oh look at that", "after")  # and the room still doesn't count


@pytest.mark.parametrize("line, song", [
    ("No wait, make it Blur.", "Blur"), ("Actually, play some Queen instead", "some Queen"), ("no I said Adele", "Adele"),
    ("No, make it louder", ""), ("Actually make it stop", ""), ("No, make it five", ""), ("Make it Blur", ""), ("no I said a ten minute timer", ""), ("no, I want to go to bed", ""), ("no I said turn it off", "")])
def test_changing_his_mind_about_the_song(line, song):
    from buddy.intents import other_song
    assert other_song(line) == song


def test_make_it_blur_is_instant_only_after_music(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    got = []

    async def music(a):
        got.append(a.get("query"))
        return "Playing."
    brain._music = music
    conv.last_intent = "music"
    run(brain.handle("No wait, make it Blur.", conv))
    assert got == ["blur"] or got == ["Blur"]
    assert not claude.requests


@pytest.mark.parametrize("label, said", [
    ("Tennis match", "about the tennis match"), ("Ring the dentist", "to ring the dentist"), ("Book lesson", "to book lesson"),
    ("Hand in your coursework tomorrow", "to hand in your coursework"), ("feed the cat", "to feed the cat"), ("Meeting", "about the meeting")])
def test_a_reminder_is_said_in_english(label, said):
    from buddy.alarms import AlarmStore
    assert AlarmStore._to_do(label) == said


NOW = datetime(2026, 12, 15, 16, 5, tzinfo=ZoneInfo("Europe/London"))


@pytest.mark.parametrize("line, time_", [
    ("remind me tomorrow morning at eight o'clock to ring the dentist", "08:00"),  # was set for 8 in the evening
    ("remind me to ring the dentist tomorrow at nine", "09:00"), ("remind me at eight tomorrow evening to call Sam", "20:00"),
    ("remind me to call mum tomorrow at six", "18:00"), ("remind me tomorrow morning at six to feed the cat", "06:00"),
    ("remind me to water the plants at six", "18:00")])
def test_morning_means_morning(line, time_):
    assert intents.match(line, NOW, {}).args["time"] == time_


@pytest.mark.parametrize("said, asked_, answer, both", [
    ("Can you wake me up tomorrow?", "What time?", "Quarter past seven.", "Can you wake me up tomorrow at Quarter past seven"),
    ("I need you to remind me about something in the morning.", "What, and when?", "Eight o'clock, ring the dentist.",
     "remind me in the morning at Eight o'clock to ring the dentist"),
    ("Can you remind me to do something later?", "What, and when?", "Water the plants, at six.", "remind me at six to Water the plants"),
    ("Can you remind me to do something later?", "What, and when?", "What are the plants at six?", ""),
    ("Can you remind me to do something later?", "What, and when?", "Six I think", ""),
    ("Can you remind me to do something later?", "What, and when?", "Six", ""),  # still doesn't say what: Claude asks
    ("Can you wake me up tomorrow?", "What time?", "I'm so tired", ""), ("Play some music", "What?", "Seven", ""),
])
def test_the_two_halves_are_joined(said, asked_, answer, both):
    w = wanted.Wanted()
    w.after(said, asked_, "llm", {"llm"})
    assert w.joined(answer) == both
    if both:
        assert intents.match(both, NOW, {}).name in ("alarm", "reminder")


def test_the_missing_bit_sets_it_at_once(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    brain.wanted.after("I need you to remind me about something in the morning.", "What about, and what time?", "llm", {"llm"})
    r = run(brain.handle("Eight o'clock, ring the dentist.", conv))
    got = brain.alarms.list()
    assert len(got) == 1 and got[0].kind == "reminder" and "dentist" in got[0].label.lower() and not claude.requests
    assert "8 AM" in r.text and not brain.wanted.open


def test_the_voice_library_doesnt_report_to_microsoft():
    from pathlib import Path
    for f in Path("buddy").rglob("*.py"):
        code = f.read_text()
        if "import onnxruntime as ort" in code:
            assert "ort.disable_telemetry_events()" in code, f"{f}: its usage reporter is on (and crashes Python on closing)"
