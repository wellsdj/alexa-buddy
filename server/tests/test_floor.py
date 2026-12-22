"""Stage 2 (Dec 2026): one queue for everything Buddy says off its own bat. Before this, 22 places each started talking
when they liked: a failed text cut off an answer, two jobs finishing together cut each other off, a job that had waited
a minute talked over you, and a reminder was drowned by the answer to the question you'd just asked."""
import asyncio
import re
from pathlib import Path

import numpy as np

from buddy.brain import Reply
from buddy.calls import Call
from tests.test_streaming import StreamingClaude, streamed_hub


class Voice:
    """A voice that takes a moment to start, and a speaker that notes what was really heard."""
    last_engine, eleven = "fake", None

    def __init__(self, makes_in=0.03, seconds=0.15):
        self.makes_in, self.seconds = makes_in, seconds

    async def stream(self, text):
        await asyncio.sleep(self.makes_in)
        for _ in range(max(1, round(self.seconds / 0.05))):  # arrives as fast as it's spoken
            yield b"\1\0" * 800
            await asyncio.sleep(0.05)


def scene(settings, **voice):
    hub, s, board, apis = streamed_hub(settings, StreamingClaude())
    settings.update({"fact_check": False, "speak_mode": "whole", "morning_briefing": False})
    hub.tts = Voice(**voice)
    return hub, s, board


def heard(board):
    """[(text, was it heard to the end)]: what came out of the speaker, in order."""
    out = []
    for m in board.msgs:
        if m["type"] == "audio_start" and m.get("text"):
            out.append([m["text"], False])
        elif m["type"] == "audio_end" and out:
            out[-1][1] = True
    return [tuple(x) for x in out]


def test_two_things_at_once_are_said_one_after_the_other(settings):
    hub, s, board = scene(settings)

    async def go():
        await asyncio.gather(hub.announce(s, "One."), hub.announce(s, "Two."), hub.announce(s, "Three."))
    asyncio.run(go())
    assert heard(board) == [("One.", True), ("Two.", True), ("Three.", True)]


def test_news_waits_for_the_answer_and_never_cuts_it_off(settings):
    hub, s, board = scene(settings, seconds=0.5)

    async def handle(text, conv, ctx):
        return Reply("It's half past four.", intent="time")
    hub.brain.handle = handle

    async def go():
        turn = asyncio.create_task(hub.respond(s, "what time is it"))
        await asyncio.sleep(0.15)
        assert s.floor.doing() in ("talking", "thinking")
        await hub.announce(s, "That message to Sam didn't get through.")
        await turn
    asyncio.run(go())
    assert heard(board) == [("It's half past four.", True), ("That message to Sam didn't get through.", True)]


def test_news_never_talks_over_you(settings):
    """Not even after a minute, which is what a job's question used to do."""
    hub, s, board = scene(settings)

    async def go():
        s.state = "listening"
        said = await s.floor.say("By the way!", give_up_s=0.3, missed="the tennis result")
        assert said is False and not heard(board)
        assert hub.brain.missed == ["the tennis result"]  # mentioned next time, not lost
    asyncio.run(go())


def test_you_start_talking_while_its_voice_is_being_made(settings):
    hub, s, board = scene(settings, makes_in=0.2)

    async def go():
        line = asyncio.create_task(hub.announce(s, "You've got a message from Sam.", pending={"intent": "x"}))
        await asyncio.sleep(0.1)
        s.state = "listening"
        await asyncio.sleep(0.3)
        assert not heard(board) and s.state == "listening"  # not a sound, and it's still listening
        assert hub.conv.pending is None  # your words aren't taken as the answer to something you never heard
        s.state = "idle"
        assert await line
    asyncio.run(go())
    assert heard(board) == [("You've got a message from Sam.", True)]
    assert sum("Sam" in m["content"] for m in hub.conv.history) == 1  # in the conversation once


def test_a_question_gets_its_answer_before_other_news(settings):
    hub, s, board = scene(settings)

    async def go():
        hub.conv.pending = {"intent": "send"}  # "Shall I send it?"
        hub.conv.last_active = __import__("time").time()
        news = asyncio.create_task(hub.announce(s, "The tennis courts are free."))
        await asyncio.sleep(0.25)
        assert not heard(board)
        hub.conv.pending = None
        await news
    asyncio.run(go())
    assert len(heard(board)) == 1


def test_a_line_that_is_no_longer_true_is_not_said(settings):
    hub, s, board = scene(settings)
    assert asyncio.run(hub.announce(s, "I'm still working on it.", ready=lambda: None)) is False
    assert not heard(board) and not hub.conv.history


async def said(hub, n):
    """Until this many reminders have been said once."""
    for _ in range(200):
        if sum(1 for o in hub.reminders.open.values() if o.times) >= n:
            return
        await asyncio.sleep(0.05)


def test_two_reminders_due_together_are_both_said_whole(settings):
    hub, s, board = scene(settings, seconds=0.4)
    a, b = (hub.alarms.add_alarm("07:00", kind="reminder", label=x) for x in ("feed the cat", "pack PE kit"))

    async def go():
        await asyncio.gather(hub.alarm_fired(s, a.id, "reminder"), hub.alarm_fired(s, b.id, "reminder"))
        await said(hub, 2)
    asyncio.run(go())
    assert heard(board) == [("Here's your reminder: feed the cat.", True), ("Here's your reminder: pack PE kit.", True)]


def test_a_reminder_goes_first_and_the_answer_follows(settings):
    """A reminder due while Buddy was thinking: the answer used to start over the top of it."""
    hub, s, board = scene(settings, seconds=0.4)

    async def handle(text, conv, ctx):
        await asyncio.sleep(1.75)  # ready just as the reminder is being said (it waits 1.6 s for its chime)
        return Reply("Paris.", intent="llm")
    hub.brain.handle = handle
    a = hub.alarms.add_alarm("07:00", kind="reminder", label="feed the cat")

    async def go():
        turn = asyncio.create_task(hub.respond(s, "what's the capital of France"))
        await asyncio.sleep(0.05)
        await hub.alarm_fired(s, a.id, "reminder")
        await turn
        await said(hub, 1)
    asyncio.run(go())
    (first, whole), (second, whole2) = heard(board)
    assert first == "Here's your reminder: feed the cat." and whole
    assert second.endswith("Paris.") and whole2


def test_a_reminder_waits_for_a_phone_call_to_end(settings):
    hub, s, board = scene(settings)
    a = hub.alarms.add_alarm("07:00", kind="reminder", label="feed the cat")

    async def go():
        s.call = Call(s, "Sam", "key")
        await s.call_audio_start()
        due = asyncio.create_task(hub.alarm_fired(s, a.id, "reminder"))
        await asyncio.sleep(1.8)
        assert not heard(board) and s.state == "speaking" and "stop_audio" not in [m["type"] for m in board.msgs]
        s.call = None
        await s.call_audio_end()
        await due
        await said(hub, 1)
    asyncio.run(go())
    assert heard(board) == [("Here's your reminder: feed the cat.", True)]


def test_a_reminder_does_not_stop_buddy_hearing_the_board(settings):
    """The connection's loop waited for the whole reminder to be said, so nothing from the board got in meanwhile
    (not "hey buddy", not even "I've finished playing")."""
    hub, s, board = scene(settings)
    a = hub.alarms.add_alarm("07:00", kind="reminder", label="feed the cat")

    async def go():
        await asyncio.wait_for(s.on_message({"type": "alarm_fired", "id": a.id, "kind": "reminder"}), timeout=0.5)
        await asyncio.sleep(2.2)
    asyncio.run(go())
    assert heard(board) == [("Here's your reminder: feed the cat.", True)]


def test_a_sound_effect_never_cuts_buddy_off(settings):
    hub, s, board = scene(settings, seconds=1.5)

    async def go():
        line = asyncio.create_task(hub.announce(s, "One."))
        while s.state != "speaking":
            await asyncio.sleep(0.01)
        seq = s.seq
        await s.play_sound(b"\1\0" * 1600)
        assert s.seq == seq
        await line
    asyncio.run(asyncio.wait_for(go(), 5))
    assert heard(board) == [("One.", True)]


def test_a_sound_effect_does_not_hold_up_the_answer(settings):
    """Its end was worked out on one clock and read on another, so an answer could wait 2 seconds for a short noise."""
    hub, s, board = scene(settings)
    import time

    class SlowBoard(type(board)):
        async def send_bytes(self, data):
            await asyncio.sleep(0.2)  # still sending the noise when the answer is ready

    async def go():
        s.ws.__class__ = SlowBoard
        noise = asyncio.create_task(s.play_sound(b"\1\0" * 4800))  # 0.3 s
        await asyncio.sleep(0.01)
        t0 = time.monotonic()
        asyncio.create_task(s.speak("Paris."))
        while not heard(board):
            await asyncio.sleep(0.01)
        await noise
        return time.monotonic() - t0
    assert asyncio.run(go()) < 1.0


def test_what_was_waiting_is_kept_when_the_desk_unit_goes(settings):
    hub, s, board = scene(settings)

    async def go():
        s.state = "listening"
        line = asyncio.create_task(hub.announce(s, "You've got a message from Sam.", missed="a text from Sam"))
        await asyncio.sleep(0.05)
        hub.remove(s)
        assert await line is False
    asyncio.run(go())
    assert hub.brain.missed == ["a text from Sam"]


def test_a_jobs_question_survives_the_desk_unit_reconnecting(settings):
    hub, s, board = scene(settings)
    hub.RECONNECTS_WITHIN_S = 0.05

    async def go():
        s.state = "listening"
        asked = asyncio.create_task(hub.online_say("Which court do you want?", True))
        await asyncio.sleep(0.05)
        hub.remove(s)
        from buddy.hub import Session
        again = Session(hub, s.ws, "device", "esp32")
        hub.sessions[again.id] = again
        s.ws.session = again
        await asyncio.wait_for(asked, 5)
    asyncio.run(go())
    assert [t for t, _ in heard(board)] == ["Which court do you want?"]
    assert hub.conv.pending == {"intent": "online_answer"}


def test_one_bad_line_does_not_silence_the_rest(settings):
    hub, s, board = scene(settings)

    def broken():
        raise RuntimeError("oops")

    async def go():
        return await asyncio.gather(hub.announce(s, "One.", ready=broken), hub.announce(s, "Two."))
    assert asyncio.run(go()) == [False, True] and heard(board) == [("Two.", True)]


def test_nothing_goes_round_the_queue():
    """The rule that keeps this fixed. Speaking directly is only for answering what was just said; the sound itself is
    only sent from mouth.py, music.py (and Spotify's music, spotify_speaker.py) and the alarm's tune. Something new to say? Use hub.announce."""
    src = {p.name: p.read_text() for p in (Path(__file__).parents[1] / "buddy").glob("*.py")}
    answers = {"_finish_capture", "process_audio", "_respond", "_finish_streamed", "_answer_to_who", "_save_who",
               "_voice_correction"}
    where = None
    for line in src["hub.py"].splitlines():
        m = re.match(r"    (?:async )?def (\w+)", line)
        where = m.group(1) if m else where
        if ".speak(" in line:
            assert where in answers, f"{where} speaks directly: use announce()"
    for name, text in src.items():
        if name not in ("hub.py", "floor.py"):
            assert ".speak(" not in text, name
        if name not in ("mouth.py", "music.py", "spotify_speaker.py", "hub.py"):
            assert '"audio_start"' not in text, name
    assert src["hub.py"].count('"audio_start"') == 1
