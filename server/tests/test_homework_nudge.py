"""Homework due next school day is mentioned once, after an answer, and told when they ask."""
from datetime import date

import pytest

from buddy import banter, homework
from buddy.brain import Conversation
from tests.test_llm_brain import make_brain, run

READING = ("Maths: worksheet on ratios, due Monday 14 Dec. French: learn ten verbs, due Wednesday 16 Dec. "
           "Geography: finish the river map, due Monday.")


def at_the_weekend(brain, monkeypatch, day=(2026, 12, 12)):
    from datetime import datetime
    now = datetime(*day, 11, 0, tzinfo=brain.now().tzinfo)
    monkeypatch.setattr(brain, "now", lambda: now)


def test_what_is_due_next():
    monday = date(2026, 12, 14)
    assert homework.due(READING, monday) == ["Maths: worksheet on ratios, due Monday 14 Dec.",
                                             "Geography: finish the river map, due Monday."]
    assert homework.due(READING, date(2026, 12, 21)) == ["Geography: finish the river map, due Monday."]
    assert not homework.due("No homework due.", monday) and not homework.due("", monday)


def test_nudged_once_after_an_answer_and_told_when_asked(settings, apis, claude, monkeypatch):
    homework.save(settings.data_dir, READING)
    brain = make_brain(settings, apis, claude)
    at_the_weekend(brain, monkeypatch)
    nudges, conv = [], Conversation()
    brain.nudge = lambda line, pending: (nudges.append(line), setattr(conv, "pending", pending))
    r = run(brain.handle("set a timer for five minutes", conv))
    assert "timer" in r.text.lower() and len(nudges) == 1 and "something to tell you" in nudges[0]
    r = run(brain.handle("yeah what did you want to tell me", conv))
    assert "due on Monday" in r.text and "ratios" in r.text and "verbs" not in r.text
    run(brain.handle("set a timer for six minutes", conv))
    assert len(nudges) == 1  # once a day
    assert "ratios" in run(brain.handle("what did you want to tell me", conv)).text  # any time they ask


def test_no_thank_you_and_no_nudge_after_thanks_or_with_nothing_due(settings, apis, claude, monkeypatch):
    homework.save(settings.data_dir, READING)
    brain = make_brain(settings, apis, claude)
    at_the_weekend(brain, monkeypatch)
    nudges, conv = [], Conversation()
    brain.nudge = lambda line, pending: (nudges.append(line), setattr(conv, "pending", pending))
    run(brain.handle("thanks", conv))
    run(brain.handle("stop", conv))
    assert not nudges
    run(brain.handle("set a timer for five minutes", conv))
    assert run(brain.handle("not now", conv)).text == homework.LATER
    homework.save(settings.data_dir, "No homework due.")
    brain = make_brain(settings, apis, claude)
    at_the_weekend(brain, monkeypatch, (2026, 12, 13))
    brain.nudge = lambda line, pending: nudges.append(line)
    run(brain.handle("set a timer for five minutes", Conversation()))
    assert len(nudges) == 1


def test_the_reading_survives_a_restart(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.memory.add("Homework from Bromcom, checked Sun 13 Dec at 05:00: " + READING, "plans", source="learned")
    assert homework.latest(settings.data_dir, brain.memory.list())[1] == READING


def test_music_gets_a_bit_of_cheek_and_nothing_else_does(monkeypatch):
    monkeypatch.setattr(banter, "CHANCE", 1.0)
    assert banter.music("Playing Jazz.").endswith(" Playing Jazz.") and banter.music("Playing Jazz.") != "Playing Jazz."
    for plain in ("", "I couldn't find that in your music folder.", "Nothing's playing right now."):
        assert banter.music(plain) == plain


def test_it_is_said_after_the_answer_and_never_over_it(settings):
    import asyncio

    from buddy.brain import Reply
    from tests.test_floor import heard, scene
    hub, s, board = scene(settings, seconds=0.3)

    async def handle(text, conv, ctx):
        hub.brain.nudge("Oh, and I want to tell you something.", {"intent": "nudge"})
        return Reply("It's half past four.", intent="time")
    hub.brain.handle = handle

    async def go():
        await hub.respond(s, "what time is it")
        for _ in range(100):
            if len(heard(board)) > 1 and heard(board)[-1][1]:
                break
            await asyncio.sleep(0.05)
    asyncio.run(go())
    assert heard(board) == [("It's half past four.", True), ("Oh, and I want to tell you something.", True)]
    assert hub.brain.nudge and hub.conv.pending == {"intent": "nudge"}
