"""Plan S phase 3e: Buddy knows what it set. Asking to change an alarm never gets "that was never set" (check-up, 16 Dec)."""
from __future__ import annotations

import asyncio

from buddy.brain import Conversation
from tests.test_claude import make_brain


def run(c):
    return asyncio.run(c)


def test_the_prompt_lists_what_is_set_with_ids_so_a_change_can_find_it(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    al = brain.alarms.add_alarm("07:00", "weekdays", "school")
    timer = brain.alarms.add_timer(600, "pasta")
    static, dynamic = run(brain.system_parts())
    assert "Set right now" in dynamic and al.id in dynamic and timer.id in dynamic
    from buddy.brain import SYSTEM
    assert "change_alarm" in SYSTEM  # and it's told how to change one


def test_nothing_set_says_so_in_the_prompt(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    _, dynamic = run(brain.system_parts())
    assert "Set right now: nothing" in dynamic


def test_change_alarm_moves_the_time_and_keeps_the_rest(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    al = brain.alarms.add_alarm("07:00", "weekdays", "school")
    brain.alarms.set_then(al.id, "take your PE kit")
    conv = Conversation()
    result, spoken, _ = run(brain.tool_change_alarm({"id": al.id, "time": "07:30"}, conv, {}))
    again = brain.alarms.get(al.id)
    assert again.time == "07:30" and again.days == [0, 1, 2, 3, 4] and again.label == "school"
    assert again.then == "take your PE kit" and again.id == al.id
    assert "7:30" in spoken and "school" not in spoken.lower() or "7:30" in spoken


def test_change_alarm_can_rename_and_change_the_days(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    al = brain.alarms.add_alarm("07:00", "weekdays", "school")
    run(brain.tool_change_alarm({"id": al.id, "label": "swimming", "repeat": "weekends"}, Conversation(), {}))
    again = brain.alarms.get(al.id)
    assert again.label == "swimming" and again.days == [5, 6] and again.time == "07:00"


def test_an_unknown_id_lists_what_is_set_instead_of_saying_it_never_was(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    al = brain.alarms.add_alarm("07:00", None, "gym")
    result, spoken, _ = run(brain.tool_change_alarm({"id": "zzzz", "time": "08:00"}, Conversation(), {}))
    assert result.startswith("error") and al.id in result  # Claude is shown the real list, to pick the right one
    assert spoken == ""


def test_change_alarm_on_a_one_off_moves_it_to_the_next_time_that_hour_comes(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    al = brain.alarms.add_alarm("07:00", None, "")
    before = brain.alarms.get(al.id).at
    run(brain.tool_change_alarm({"id": al.id, "time": "09:15"}, Conversation(), {}))
    after = brain.alarms.get(al.id)
    assert after.at != before and brain.alarms.now_local(after.at).strftime("%H:%M") == "09:15"


def test_the_tool_is_offered_to_claude(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    from buddy.skills.alarms import AlarmSkill
    assert "change_alarm" in [t["function"]["name"] for t in AlarmSkill.TOOLS]
