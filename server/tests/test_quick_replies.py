"""Dec 2026: "it's terribly slow" and "it says one sec way too much". The log showed why: in 77 of 134 turns the answer
was finished and then waited (0.8 s in the middle case) for a "one sec" line to end, or for the "was that for me?"
check. And every sentence waited out the full end-of-speech pause, even one that was plainly over."""
import asyncio
import time

import numpy as np
import pytest

from buddy import replay
from buddy.brain import Conversation, Reply
from buddy.listening import finished, plainly_a_request
from tests.test_llm_brain import make_brain, run
from tests.test_quiet_wake import setup
from tests.test_streaming import sse, StreamingClaude, streamed_hub


# ---------- knowing when you've finished ----------
def test_a_whole_question_or_command_is_finished():
    for said in ("Hey buddy, what's the weather?", "Can you tell me if I have any alarms on?", "Go to volume fifteen.",
                 "Off", "Okay, thanks. Off."):
        assert finished(said), said


def test_a_sentence_that_trails_off_is_not_finished():
    for said in ("Hey buddy.", "Hey buddy", "Remind me to", "Can you tell me the", "Tell me the weather tomorrow at",
                 "What's the weather today and?", "I was thinking about tomorrow.", "Yes.", ""):
        assert not finished(said), said
    assert finished("Yes.", asked=True) and finished("Half seven.", asked=True)


def listening(settings, heard, follow_up="", silent=None, quiet_ms=480):
    """A listen where they've said `heard` and then gone quiet for a bit. Returns whether Buddy stopped waiting."""
    settings.update({"end_of_speech_ms": 800})
    hub, s, ws, spoken = setup(settings, heard)
    ended = []

    async def finish(reason):
        ended.append(reason)

    async def go():
        await s.start_listening(earcon=False, silent=silent)
        s.follow_up = follow_up
        s._finish_capture = finish
        await s._on_audio(np.zeros(16000, np.int16), None, [0.9] * 30)
        for _ in range(round(quiet_ms / 32)):
            await s._on_audio(np.zeros(512, np.int16), None, [0.01])
            await asyncio.sleep(0.005)
    asyncio.run(go())
    return bool(ended), hub


def test_a_finished_question_is_answered_without_waiting_out_the_pause(settings):
    assert listening(settings, "What time is the film on?")[0]
    assert not listening(settings, "What time is the film on?", quiet_ms=350)[0]  # still a short pause first


def test_an_unfinished_sentence_gets_the_whole_pause(settings):
    assert not listening(settings, "Can you remind me to")[0]
    assert not listening(settings, "What time is the film on?", silent="room")[0]  # (talk that may not be for Buddy)


# ---------- "was that for me?" ----------
def test_a_request_after_hey_buddy_is_not_checked():
    assert plainly_a_request("what do I need to bring to school tomorrow for food tech?")
    assert plainly_a_request("I want you to tell me the weather tomorrow at eight")
    assert not plainly_a_request("Oh my god, you went to Barcelona? That's crazy. So cheap.")


def test_things_buddy_does_are_not_checked_in_a_follow_up(settings):
    hub, s, ws, spoken = setup(settings, "")
    hub.conv.last_reply = "It's sunny."

    async def check(text):
        task = hub._start_judge(text, follow_up=True)
        if task:
            task.cancel()
        return task is not None
    assert not asyncio.run(check("Can you turn the volume up?"))
    assert not asyncio.run(check("And what's the weather tomorrow?"))
    assert asyncio.run(check("What's up?"))  # said to their mum, Dec 2026
    assert asyncio.run(check("Mum, have you seen my charger?"))


@pytest.mark.real_for_buddy_check
@pytest.mark.parametrize("for_buddy", [True, False])
def test_the_answer_is_got_ready_during_the_check_but_only_said_after_a_yes(settings, for_buddy):
    claude = StreamingClaude()
    claude.script = [sse(["I think it's ", "a good film."])]
    hub, s, board, apis = streamed_hub(settings, claude)
    # (Plan A: by default Buddy only keeps listening after a question; this test is about timing, so it listens after
    # every answer)
    settings.update({"fact_check": False, "follow_up": "always"})
    hub.conv.last_reply = "Sure."
    apis.transcripts = ["I saw that new film at the weekend with my cousin."]
    at = {}

    async def addressed(*a):
        await asyncio.sleep(0.4)
        at["checked"] = time.monotonic()
        at["sound_before"] = board.audio
        return for_buddy
    hub.judge.addressed = addressed
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5, follow_up="after"))
    assert hub.tts.said  # got ready while it was being checked
    assert at["sound_before"] == 0  # not a sound until then
    assert (board.audio > 0) == for_buddy
    assert s.state == ("listening" if for_buddy else "idle")  # (after an answer it listens for a reply)
    assert any("good film" in m["content"] for m in hub.conv.history) == for_buddy


# ---------- "one sec" never holds up the answer ----------
def test_a_one_sec_that_has_not_started_is_dropped_when_the_answer_is_ready(settings):
    hub, s, ws, spoken = setup(settings, "")
    del s.speak  # the real one
    said = []

    class SlowVoice:
        last_engine = "fake"
        eleven = None

        async def stream(self, text):
            if text == "One sec.":
                await asyncio.sleep(2)  # its sound hasn't arrived yet
            said.append(text)
            yield b"\1\0" * 4000
    hub.tts = SlowVoice()

    async def go():
        await s.interim("One sec.")
        await asyncio.sleep(0.05)
        s.playback_done.set()
        t0 = time.monotonic()
        task = asyncio.create_task(s.speak("Paris."))
        while not said:
            await asyncio.sleep(0.01)
        took = time.monotonic() - t0
        s.playback_done.set()
        task.cancel()
        return took
    assert asyncio.run(go()) < 0.5 and said == ["Paris."]


# ---------- lines the replay showed going the wrong way ----------
def test_the_weather_is_not_the_timetable(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    assert brain._timetable_quick("What's the weather today?") is None
    assert brain._timetable_quick("You've got problems, what's going on?") is None
    assert brain._timetable_quick("What lessons have I got on Friday?") is not None


def test_talking_about_an_alarm_does_not_start_setting_one():
    from datetime import datetime
    from buddy import intents
    now = datetime(2026, 12, 8, 16, 30)
    for said in ("No alarm.", "Did you set the alarm properly?", "I don't want you to set an alarm"):
        assert intents.match(said, now) is None, said
    assert intents.match("No, set an alarm for seven", now).name == "alarm"
    assert intents.match("don't forget to set an alarm for seven", now).name == "alarm"
    # A weather report for later isn't the weather now...
    assert intents.match("Tell me the weather tomorrow at eight", now) is None
    assert intents.match("What's the weather tomorrow at eight?", now).name == "weather"  # ...but this is


def test_whats_that_with_no_music_on_goes_to_claude(settings, apis, claude):
    from tests.fakes import claude_message, claude_text
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("What's what?"))]
    assert run(brain.handle("What's that?", Conversation())).text == "What's what?"


def test_plain_weather_is_said_at_once(settings, apis, claude):
    settings.update({"reword_replies": True})
    brain = make_brain(settings, apis, claude)
    run(brain.handle("Hey buddy, what's the weather?", Conversation()))
    assert not claude.requests


# ---------- the safety net itself ----------
def test_replay_notices_a_change_and_a_crash(tmp_path, capsys, monkeypatch):
    (tmp_path / "timings.jsonl").write_text('{"text": "What time is it?"}\n{"text": "Volume 8"}\nnot json\n{"text": ""}\n')
    assert replay.main([], tmp_path) == 0  # the first run is the one to compare with
    assert replay.main([], tmp_path) == 0 and "0 handled differently" in capsys.readouterr().out

    async def broken(self, text, conv, ctx=None):
        if "time" in text:
            raise KeyError("oops")
        return Reply("", intent="llm")
    monkeypatch.setattr("buddy.brain.Brain.handle", broken)
    assert replay.main([], tmp_path) == 1
    out = capsys.readouterr().out
    assert '"Volume 8": was volume [volume], now llm' in out and "CRASHED: KeyError" in out
