"""Reminders you can't miss (22 Dec 2026): your sound, every five minutes for half an hour, and told properly if missed."""
from __future__ import annotations

import asyncio
import json
import time
import wave
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from buddy import reminders
from buddy.alarms import Alarm, BOARD_LATE_S
from buddy.reminders import line, missed_words, when_set
from tests.test_listen_fixes import setup

UK = ZoneInfo("Europe/London")
TUE = datetime(2026, 12, 22, 9, 0, tzinfo=UK)


def at(day, h, m=0):
    return datetime(2026, 12, day, h, m, tzinfo=UK).timestamp()


@pytest.mark.parametrize("created,said", [
    (at(22, 7), "this morning"), (at(21, 22, 54), "last night"), (at(22, 0, 30), "last night"), (at(21, 9), "yesterday morning"),
    (at(15, 9), "on 15 December"), (at(17, 8), "on Thursday morning"), (at(18, 18), "on Friday evening")])
def test_when_you_set_it(created, said):
    assert when_set(created, TUE) == said


def test_what_you_missed_says_when_you_set_it():
    a = Alarm(id="a", kind="alarm", created=at(18, 8))
    assert line([missed_words(a, datetime(2026, 12, 22, 7, 30, tzinfo=UK), TUE)]) == \
        "Oh, and by the way, you missed the 7:30 AM alarm that you set on Friday morning."
    r = Alarm(id="r", kind="reminder", label="feed the cat", created=at(21, 22))
    assert missed_words(r, datetime(2026, 12, 21, 23, 0, tzinfo=UK), TUE) == \
        "the 11 PM reminder yesterday that you set last night: feed the cat"
    assert line(["one", "two"]).startswith("Oh, and by the way, you missed 2 things. One. Two.")


def test_the_boards_own_chime_is_only_a_late_backup(settings):
    hub, *_ = setup(settings, "")
    r, t = hub.alarms.add_reminder_in(60, "bins"), hub.alarms.add_timer(60)
    fires = {f["id"]: f["at"] for f in hub.alarms.device_schedule()}
    assert abs(fires[r.id] - r.at - BOARD_LATE_S) <= 1 and abs(fires[t.id] - t.at) <= 1


@pytest.fixture
def quick(monkeypatch):
    """Five minutes is 0.2 s here, half an hour 0.6 s and "heard it" 0.05 s."""
    for k, v in (("EVERY_S", 0.2), ("FOR_S", 0.6), ("HEARD_S", 0.05)):
        monkeypatch.setattr(reminders, k, v)


def scene(settings, monkeypatch):
    hub, s, ws, spoken = setup(settings, "")

    async def announce(sess, text, note="", ready=None, sound="", **kw):
        if ready is not None:
            text = (ready() or {}).get("text", "")
        if text:
            spoken.append((sound, text))
        return bool(text)
    monkeypatch.setattr(hub, "announce", announce)
    return hub, s, spoken


def test_it_repeats_for_half_an_hour_then_counts_as_missed(settings, monkeypatch, quick):
    hub, s, spoken = scene(settings, monkeypatch)

    async def go():
        a = hub.alarms.add_reminder_in(1, "bins")
        assert hub.reminders.begin(s, a)
        assert not hub.reminders.begin(s, a)  # the desk unit's late copy changes nothing
        await asyncio.sleep(1.2)
    asyncio.run(go())
    assert spoken == [("reminder", "Here's your reminder: bins.")] + [("reminder", "Reminder: bins.")] * 3
    assert len(hub.brain.missed) == 1 and hub.brain.missed[0].endswith("bins") and not hub.reminders.open


def test_answering_straight_away_ends_it_and_nothing_was_missed(settings, monkeypatch, quick):
    hub, s, spoken = scene(settings, monkeypatch)

    async def go():
        hub.reminders.begin(s, hub.alarms.add_reminder_in(1, "bins"))
        await asyncio.sleep(0.02)
        hub.reminders.talked()
        await asyncio.sleep(0.5)
    asyncio.run(go())
    assert len(spoken) == 1 and hub.brain.missed == []


def test_talking_later_ends_it_and_says_so_after_the_task(settings, monkeypatch, quick):
    hub, s, spoken = scene(settings, monkeypatch)

    async def go():
        hub.reminders.begin(s, hub.alarms.add_reminder_in(1, "bins"))
        await asyncio.sleep(0.12)
        hub.reminders.talked()
        await hub.reminders.tell(s)
        await asyncio.sleep(0.3)
    asyncio.run(go())
    assert len(spoken) == 2 and spoken[1][1].startswith("Oh, and by the way, you missed the") and hub.brain.missed == []


def test_a_restart_forgets_nothing(settings, monkeypatch):
    hub, s, spoken = scene(settings, monkeypatch)

    async def go():
        hub.brain.add_missed("the 7 AM alarm")
        hub.reminders.open["x"] = reminders.Open(Alarm(id="x", kind="reminder", label="bins"), hub.brain.now())
        hub.reminders.save()
    asyncio.run(go())
    fresh = SimpleNamespace(settings=settings, brain=SimpleNamespace(missed=[]))
    fresh.brain.add_missed = fresh.brain.missed.append
    reminders.Reminders(fresh).load()
    assert len(fresh.brain.missed) == 2 and "bins" in fresh.brain.missed[1]


def test_your_sound_is_loud_and_the_voice_after_it_is_not(settings, monkeypatch):
    hub, s, ws, _ = setup(settings, "")
    d = settings.data_dir / "sounds"
    d.mkdir(parents=True, exist_ok=True)
    with wave.open(str(d / "reminder.wav"), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
        w.writeframes((np.sin(np.arange(1600) / 5) * 3000).astype(np.int16).tobytes())
    settings.update({"volume": 3})
    pcm = np.frombuffer(hub.sounds.own("reminder"), np.int16)
    assert abs(pcm).max() > 20000  # levelled: a quiet file is still heard

    async def go():
        await asyncio.sleep(0)
        ws.sent.clear()
        await hub.play_user_sound(s, "reminder")
    asyncio.run(go())
    seen = [m.get("level", m["type"]) for m in ws.sent if m["type"] in ("volume", "audio_start", "audio_end")]
    assert seen == [7, "audio_start", "audio_end", 3] and settings["volume"] == 3


def test_choosing_a_volume_in_the_morning_stops_the_climb(settings, monkeypatch):
    hub, *_ = setup(settings, "")
    settings.update({"volume": 3, "night_saved_volume": 8})
    monkeypatch.setattr(hub.brain, "now", lambda: TUE.replace(hour=7, minute=2))
    hub.brain._set_volume(3, hub.conv)
    monkeypatch.setattr(hub.brain, "now", lambda: TUE.replace(hour=10))
    hub.night_check()
    assert settings["volume"] == 3
