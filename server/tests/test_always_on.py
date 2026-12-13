"""Plugged in all day (Dec 2026): a wake-up alarm with things to tell, nothing dropped without saying so, no getting
stuck on "thinking", no joining in other people's talk, and not hearing itself."""
import asyncio
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from buddy import hub as hub_mod
from buddy import intents
from buddy.hub import Hub, Session
from tests.test_alarm_pause import FakeWS


def setup(settings):
    settings.update({"fact_check": False, "speak_mode": "whole", "morning_briefing": True})
    hub = Hub(settings)
    ws = FakeWS()
    s = Session(hub, ws, "device", "desk")
    hub.sessions = {s.id: s}
    said = []

    async def announce(session, text, *a, **k):
        said.append(text)
        return True
    hub.announce = announce

    async def weather(day):
        return "It's 8 degrees and dry."
    hub.weather.spoken = weather
    return hub, s, ws, said


def at(hour):
    now = datetime.now(ZoneInfo("Europe/London"))
    return now.replace(hour=hour, minute=0, second=0, microsecond=0)


def clock(monkeypatch, hour):
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return at(hour).astimezone(tz) if tz else at(hour)
    monkeypatch.setattr(hub_mod, "datetime", Fixed)


def test_wake_me_with_things_to_remind_me(settings, monkeypatch):
    clock(monkeypatch, 8)
    hub, s, _, said = setup(settings)
    a = hub.alarms.add_alarm("08:00", None, "")
    hub.alarms.set_then(a.id, "take your PE kit")
    async def go():
        await hub.alarm_fired(s, a.id, "alarm")
        await hub.alarm_stopped(s, a.id, "button")
    asyncio.run(go())
    assert "8 degrees" in said[-1] and "take your PE kit" in said[-1]


def test_the_briefing_still_comes_when_the_alarm_broke_into_a_conversation(settings, monkeypatch):
    clock(monkeypatch, 8)
    hub, s, _, said = setup(settings)
    a = hub.alarms.add_alarm("08:00", None, "")
    hub.alarms.set_then(a.id, "text Sam")

    async def resume(*args):
        pass
    hub._resume_after_alarm = resume

    async def go():
        await hub.alarm_fired(s, a.id, "alarm")
        s.paused = {"what": "listening"}
        await hub.alarm_stopped(s, a.id, "button")
    asyncio.run(go())
    assert "text Sam" in said[-1]


def test_a_wake_up_nobody_answers_rings_again_then_says_what_was_missed(settings, monkeypatch):
    clock(monkeypatch, 8)
    hub, s, _, _ = setup(settings)
    a = hub.alarms.add_alarm("08:00", None, "school")
    hub.alarms.set_then(a.id, "take your PE kit")
    ringing = a

    async def ring_out(alarm_id):
        await hub.alarm_fired(s, alarm_id, "alarm")
        await hub.alarm_stopped(s, alarm_id, "timeout")
    for _ in range(hub_mod.ALARM_TRIES - 1):
        asyncio.run(ring_out(ringing.id))
        [ringing] = hub.alarms.list()
        assert ringing.then == "take your PE kit" and hub.brain.missed == []
    asyncio.run(ring_out(ringing.id))
    assert hub.alarms.list() == []
    assert "PE kit" in hub.brain.missed[-1]


def test_an_alarm_that_never_rang_is_said_not_dropped(settings):
    hub, _, _, _ = setup(settings)
    hub.alarms.add_reminder_in(1, "water the plants")
    hub.note_overdue(time.time() + 30 * 60)
    assert hub.alarms.list() == [] and "water the plants" in hub.brain.missed[-1]
    assert "alarm_missed" in (settings.data_dir / "events.jsonl").read_text()


def test_stuck_on_thinking_is_put_right(settings):
    hub, s, ws, said = setup(settings)

    async def go():
        hung = asyncio.create_task(asyncio.sleep(999))
        s.reply_task = hung
        await s.set_state("thinking")
        await hub.unstick(100.0)
        assert s.state == "thinking"
        await hub.unstick(101.0 + hub_mod.STUCK_THINKING_S)
        await asyncio.sleep(0.05)
        assert hung.cancelled()
    asyncio.run(go())
    assert s.state == "idle" and said and ws.sent[-1] == {"type": "state", "state": "idle"}


@pytest.mark.parametrize("line", ["Yeah.", "Come here, good dog.", "I'll tidy that up.", "Right, I see.",
                                  "All finished then."])
def test_family_talk_after_an_answer_is_dropped(settings, line):
    hub, _, _, _ = setup(settings)
    assert hub._chatter(line, "after")


@pytest.mark.parametrize("line", ["Is it going to rain tomorrow?", "Can you set a timer for five minutes", "Stop.",
                                  "And tomorrow?", "No, the other one.", "A bit shorter", "Hey buddy, I've finished."])
def test_a_real_follow_up_still_counts(settings, line):
    hub, _, _, _ = setup(settings)
    assert not hub._chatter(line, "after")


def test_an_answer_to_its_question_is_never_chatter(settings):
    hub, _, _, _ = setup(settings)
    assert not hub._chatter("Yeah.", "question")


def test_its_own_words_are_not_heard_as_yours():
    said = "It's going to be sunny this afternoon with a high of twelve degrees."
    assert intents.is_echo("sunny this afternoon with a high of twelve", said)
    assert intents.is_echo("twelve degrees.", said)
    assert not intents.is_echo("what about tomorrow afternoon then", said)
    assert not intents.is_echo("The second one.", "Do you want the first one or the second one?")


@pytest.mark.parametrize("line", ["Buddy merch would be brilliant, honestly.", "Buddy stickers on the fridge look silly.",
                                  "Body language is what it is about."])
def test_talking_about_buddy_is_not_calling_it(line):
    assert intents.about_buddy(line)


@pytest.mark.parametrize("line", ["Buddy, what's the time?", "Buddy set a timer for five minutes", "Hey buddy, hello",
                                  "Buddy.", "Buddy what time is it"])
def test_calling_buddy_still_works(line):
    assert not intents.about_buddy(line)
