"""Smart reminders (Dec 2026): "every Friday, check if I've got Food Tech homework, and if I do, remind me a few
days before". Set up by voice; at the time Buddy does the check itself on the Mac and only speaks if there's
something to tell. A reminder nobody heard turns on a slow green light on the desk unit, and Buddy mentions it
the next time you talk."""
import asyncio
import time

from buddy.alarms import AlarmStore
from buddy.brain import Conversation
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_llm_brain import make_brain, run
from tests.test_quiet_wake import setup

FOOD_TECH = ("Check Bromcom for Food Tech homework. If there is some, tell them what it is and when it's due, "
             "and set a reminder 3 days before it's due")


def test_a_check_is_stored_but_never_sent_to_the_board(tmp_path):
    store = AlarmStore(tmp_path / "alarms.json")
    a = store.add_check("16:30", FOOD_TECH, "fridays", "Food Tech homework")
    store.add_alarm("07:00", "weekdays")
    again = AlarmStore(tmp_path / "alarms.json")  # kept across restarts, with its task
    assert again.get(a.id).task == FOOD_TECH and again.get(a.id).kind == "check"
    kinds = {f["kind"] for f in store.device_schedule()}
    assert kinds == {"alarm"}  # the board never chimes for a check: only Buddy speaks, and only if it matters
    assert "only say something if there's something to tell you" in store.confirm_text(a)
    assert "check (Food Tech homework)" in store.describe(a)


def test_set_up_by_voice(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_tool("schedule_check", {
        "task": FOOD_TECH, "label": "Food Tech homework", "time": "16:30", "repeat": "fridays"}))]
    r = run(brain.handle("every friday check if I've got food tech homework and if I do remind me a few days "
                         "before", Conversation()))
    [a] = brain.alarms.list()
    assert a.kind == "check" and a.days == [4] and a.task == FOOD_TECH
    assert r.text.startswith("Okay, I'll check that at 4:30 PM every Friday")
    assert len(claude.requests) == 1  # its own confirmation: no second round trip


def test_nothing_to_tell_means_silence(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("NOTHING"))]
    assert run(brain.run_check(FOOD_TECH, "Food Tech homework")) == ""
    assert FOOD_TECH in str(claude.requests[0]["system"])


def test_the_check_reads_homework_fresh_and_sets_the_reminder(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    read = []

    async def refresh():  # what the hub does: read Bromcom's homework page now
        read.append(1)
        brain.homework_ready = (time.time(), "Food Tech: plan a recipe, due Wednesday 16 December.")
        return True
    brain.refresh_homework = refresh
    claude.script = [
        claude_message(claude_tool("school", {"what": "homework"})),
        claude_message(claude_tool("set_reminder", {"text": "do your Food Tech recipe plan", "time": "16:30",
                                                    "date": "2099-12-13"}, id="toolu_2")),
        claude_message(claude_text("Your Food Tech check: plan a recipe, due Wednesday. I'll remind you on Sunday.")),
    ]
    said = run(brain.run_check(FOOD_TECH, "Food Tech homework"))
    assert read == [1]
    assert said.startswith("Your Food Tech check")
    assert "Food Tech: plan a recipe" in str(claude.requests[1]["messages"])  # the homework went to Claude
    assert [a.kind for a in brain.alarms.list()] == ["reminder"]
    # Inside a check, Claude only gets the tools a check needs (no going online with a report for later).
    names = {t["name"] for t in claude.requests[0]["tools"]}
    assert "school" in names and "go_online" not in names and "schedule_check" not in names


def test_the_hub_says_a_check_only_when_there_is_something(settings):
    hub, s, ws, spoken = setup(settings, "")
    a = hub.alarms.add_check("16:30", FOOD_TECH, "fridays", "Food Tech homework")

    async def quiet(task, label):
        return ""
    hub.brain.run_check = quiet
    assert asyncio.run(hub.run_check(a)) == "" and spoken == []

    async def found(task, label):
        return "Your Food Tech check: plan a recipe, due Wednesday."
    hub.brain.run_check = found
    hub.HEARD_WITHIN_S = 0

    async def go():
        await hub.run_check(a)
        hub.last_user_at = time.time() + 1  # they answered: it was heard
        await asyncio.sleep(0.05)
    asyncio.run(go())
    assert spoken == ["Your Food Tech check: plan a recipe, due Wednesday."]
    assert "plan a recipe" in hub.conv.history[-1]["content"]  # "what was that?" works afterwards
    assert hub.brain.missed == []


def test_something_missed_lights_up_and_is_said_after_the_next_task(settings):
    hub, s, ws, spoken = setup(settings, "")

    async def go():
        hub.brain.add_missed("the 7 AM reminder that you set last night: bins")
        await asyncio.sleep(0.05)
        assert {"type": "missed", "on": True} in ws.sent  # the slow green light on the desk unit
        await hub.respond(s, "what's the time")
        for _ in range(60):
            await asyncio.sleep(0.05)
            if len(spoken) > 1:
                break
    asyncio.run(go())
    assert "miss" not in spoken[0]  # the answer first, as it is
    assert spoken[1] == "Oh, and by the way, you missed the 7 AM reminder that you set last night: bins."
    assert ws.sent[-1] == {"type": "missed", "on": False} and hub.brain.missed == []


def test_nobody_connected_keeps_the_check_for_later(settings):
    hub, s, ws, spoken = setup(settings, "")
    hub.sessions = {}
    a = hub.alarms.add_check("16:30", FOOD_TECH, "fridays", "Food Tech homework")

    async def found(task, label):
        return "Plan a recipe, due Wednesday."
    hub.brain.run_check = found
    asyncio.run(hub.run_check(a))
    assert hub.brain.missed and "Plan a recipe" in hub.brain.missed[0]


def test_the_board_knows_the_missed_light():
    from pathlib import Path
    src = (Path(__file__).parents[2] / "firmware" / "buddy" / "buddy_main.cpp").read_text()
    assert '!strcmp(type, "missed")' in src and "missedNotice" in src
