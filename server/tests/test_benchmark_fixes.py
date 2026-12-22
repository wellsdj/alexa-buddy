"""Bugs the benchmark (server/bench) found on 22 Dec 2026. Each had a real sentence behind it; these keep them fixed."""
import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pytest

from buddy import honesty, intents, night
from buddy.brain import Conversation, speakable
from buddy.dates import asks_the_date
from buddy.listening import ends_asking
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_llm_brain import make_brain

run = asyncio.run
NOW = datetime(2026, 12, 15, 16, 5)


@pytest.mark.parametrize("said,sum_", [
    ("What's fifteen percent of two hundred and forty?", "240 * 15 / 100"), ("What's twelve times twelve?", "12 * 12"),
    ("what's a hundred and five divided by five", "105 / 5"), ("what is a thousand and twenty minus five", "1020 - 5")])
def test_sums_are_done_here(said, sum_):
    found = intents.match(said, NOW)
    assert found.name == "sum" and found.args["sum"] == sum_ and intents.instant("sum", said)


def test_a_sum_and_dollars_get_one_number(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    assert run(brain.handle("What's twelve times twelve?", Conversation())).text == "144."
    assert not claude.requests


@pytest.mark.parametrize("said", ["how much time is left on the film", "two and two", "make it five"])
def test_things_that_only_sound_like_commands(said):
    assert intents.match(said, NOW) is None


def test_how_long_is_left_and_cancel_that(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    run(brain.handle("set a timer for twelve minutes", conv))
    assert "12 minutes" in run(brain.handle("How wrong is left?", conv)).text  # (what the ears make of "how long")
    run(brain.handle("Cancel that.", conv))
    assert not brain.alarms.list() and not claude.requests


def test_moving_an_alarm_does_not_ask_what_time():
    assert intents.match("Make my alarm half an hour later.", NOW) is None
    assert intents.match("set an alarm", NOW).name == "alarm_needs_time"


def test_asked_for_the_date_it_says_the_date():
    day = datetime.now()
    line = f"It's {day:%A} the {day.day}th of {day:%B}."
    assert speakable(line) != line  # clutter in any other answer
    assert speakable(line, dates=False) == line
    assert asks_the_date("And what's the date?") and not asks_the_date("when is the match")


def test_codes_are_never_read_out():
    assert speakable("The alarm 4edd is for 7 AM.") == "The alarm is for 7 AM."
    assert speakable("Alarm 1234 and the alarm at 7.") == "Alarm 1234 and the alarm at 7."


def test_ring_the_dentist_after_remind_me_is_a_reminder(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    claude.script = [claude_message(claude_text("Sure, what, and what time?")),
                     claude_message(claude_tool("set_alarm", {"time": "08:00", "then": "Ring the dentist"}))]
    run(brain.handle("I need you to remind me about something in the morning.", conv))
    r = run(brain.handle("Eight o'clock, ring the dentist.", conv))
    assert [a.kind for a in brain.alarms.list()] == ["reminder"] and "remind you to ring the dentist" in r.text


def test_wake_me_and_remind_me_is_still_an_alarm(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_tool("set_alarm", {"time": "08:00", "then": "text Sam"}))]
    run(brain.handle("Could you wake me at eight and then remind me to text Sam please", Conversation()))
    assert [a.kind for a in brain.alarms.list()] == ["alarm"]


@pytest.mark.parametrize("line,yes", [
    ("I'll set that for 8 AM tomorrow.", True), ("Right, I'll change that reminder.", True),
    ("Tomorrow at 8 AM, is that right?", True), ("That's an alarm for 7 AM tomorrow.", True),
    ("Canberra.", False), ("The ball costs 5p.", False), ("Setting off early helps, because the roads fill up by eight and "
                                                         "you'd be stuck in traffic behind everyone else.", False)])
def test_what_its_doing_is_not_said_as_well_as_done(line, yes):
    assert honesty.says_what_its_doing(line) is yes


def test_the_held_line_goes_once_the_job_is_done():
    log, said = [], []
    gate = honesty.ClaimGate(lambda: log)
    gate.say = said.append
    assert gate.hold("I'll set that for 8 AM tomorrow.")
    log.append("set_alarm({}) -> ok")
    gate.release()
    assert said == []


def test_a_question_at_the_end_of_a_story_is_for_buddy():
    assert ends_asking("Four of us had a pizza bill of fifty four pounds, what's that each?")
    assert ends_asking("My mate says it's less than one. Is he right?")
    assert not ends_asking("And then he went back to Barcelona.")


def test_the_search_is_told_what_most_recent_means(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    asked = []

    async def web_search(q):
        asked.append(q)
        return "Spain."
    brain.llm.web_search = web_search
    run(brain.tool_web_search({"query": "who won the last World Cup"}, Conversation(), {}))
    run(brain.tool_web_search({"query": "who won the 1966 World Cup"}, Conversation(), {}))
    assert "most recent as of" in asked[0] and asked[1] == "who won the 1966 World Cup"


def test_the_morning_volume_catches_up_after_a_sleep():
    # the Mac slept through two steps: level 3, day volume 8, two hours after the night ended
    assert night.plan(9, 4, 8, 3, 22, 7) == (7, 8)
    assert night.plan(9, 9, 8, 3, 22, 7) == (9, -1)  # changed by hand: left alone


def soft(settings, text, name="Alex"):
    from tests.test_listen_fixes import setup, voice
    hub, s, ws, spoken = setup(settings, text)
    voice(hub, name)
    return hub, s, ws, spoken


def test_a_plain_command_in_a_known_voice_is_not_asked_about(settings):
    hub, s, ws, spoken = soft(settings, "bit quieter")
    asked = []

    async def addressed(*a, **kw):
        asked.append(a)
        return True
    hub.judge.addressed = addressed
    run(hub.process_audio(s, np.zeros(16000, np.int16), 1.0, silent="soft"))
    assert spoken and not asked


def test_haiku_says_yes_but_only_sonnet_says_no(settings):
    hub, s, ws, spoken = soft(settings, "x")

    def answers(quick_says, careful_says):
        async def addressed(text, last, since, quick=False):
            if not quick:
                await asyncio.sleep(0.02)
            return quick_says if quick else careful_says
        hub.judge.addressed = addressed

        async def go():
            return await hub._soft_judge("and the other one")
        return run(go())
    assert answers(True, False) is True
    assert answers(False, True) is True
    assert answers(False, False) is False


def test_nothing_to_say_means_no_light_and_no_sound(settings):
    """"Mum, have you seen my shoe?": rightly not answered, but the unit lit up and played a quarter second of silence."""
    hub, s, ws, spoken = soft(settings, "x")
    sent = []

    async def send_json(m):
        sent.append(m)
    s.send_json = send_json

    async def nothing():
        return
        yield b""
    run(s._play(nothing(), lambda: "", lambda: False, "idle", hold_s=0.05, engine=lambda: ""))
    not_for_me = SimpleNamespace(refused=True, gaps=0)
    run(s._play(nothing(), lambda: "I haven't seen it.", lambda: False, "idle", hold_s=0.05, engine=lambda: "", gaps=not_for_me))
    assert not [m for m in sent if m.get("type") == "audio_start"]


def test_the_week_is_in_front_of_claude(settings, apis, claude):
    from tests.fakes import make_forecast
    brain = make_brain(settings, apis, claude)
    now = datetime(2026, 12, 15, 16, 5)
    week = brain.weather._week(make_forecast(now), now)
    assert "Saturday" in week and "Thursday" in week and "Wednesday" not in week
