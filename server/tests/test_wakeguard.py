"""Plan A (Buddy 2): Buddy stops jumping in when nobody is talking to it.

Dec 2026: in the evenings, with the family chatting or a video on, Buddy kept answering things that weren't for it. A
video said something like "hey buddy", and the rest of its sentence (about underground trains) became the question.
All of these are made-up lines (never the user's real ones)."""
import asyncio
from datetime import datetime
from types import SimpleNamespace

import numpy as np

from buddy import intents, wakeguard
from buddy.skills.base import Reply
from buddy.wakeguard import Guard, Mood, WakeLog, decide_wake, decide_words, wake_position
from tests.test_quiet_wake import setup

NOW = datetime(2026, 12, 19, 20, 0)
CALM = Mood()
STRICT = Mood(True, False, "it sounds like people are chatting")
QUIET_MODE = Mood(True, True, "you asked me to keep quiet")


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


# ---------- the rules, on their own ----------
def test_a_clear_hey_buddy_in_a_quiet_room_wakes_buddy():
    assert decide_wake(0.9, True, CALM)[0] == "wake"
    assert decide_wake(0.9, True, QUIET_MODE)[0] == "wake"      # quiet mode still lets a clear one through


def test_a_faint_hit_in_a_noisy_room_is_no_longer_someone_saying_my_name():
    # It used to be "mentioned", and the judge leaned towards answering. Now the words must START with "hey buddy".
    assert decide_wake(0.3, False, CALM)[0] == "listen_unsure"
    assert decide_wake(0.3, True, CALM)[0] == "listen_wake"     # out of a quiet room it's still checked


def test_being_careful_ignores_unsure_hits_except_a_strong_one_out_of_silence():
    assert decide_wake(0.3, False, STRICT)[0] == "ignore"
    assert decide_wake(0.6, False, STRICT)[0] == "ignore"
    assert decide_wake(0.6, True, STRICT)[0] == "listen_unsure"
    assert decide_wake(0.7, True, QUIET_MODE)[0] == "ignore"     # "we're talking" mode: only a clear one


def test_the_faintest_hits_are_ignored_in_the_evening():
    ev = Mood(evening=True)
    assert decide_wake(0.2, True, ev)[0] == "ignore"
    assert decide_wake(0.4, True, ev)[0] == "listen_wake"


def test_while_talking_only_a_clear_hey_buddy_counts():
    assert decide_wake(0.9, False, CALM, speaking=True)[0] == "wake"
    assert decide_wake(0.5, False, CALM, speaking=True)[0] == "ignore"


def test_where_hey_buddy_comes_in_the_words():
    assert wake_position("Hey buddy, what time is it?") == "start"
    assert wake_position("Okay, hey buddy, what's the weather") == "start"
    assert wake_position("What time is it, hey buddy?") == "end"
    assert wake_position("and the trains on the underground hey body are always late at night") == "middle"
    assert wake_position("the trains are late") == "none"


def test_the_video_sentence_about_trains_is_ignored():
    video = "and that's why the trains on the underground hey body run every two minutes"
    assert decide_words("unsure", video)[0] == "ignore"
    assert decide_words("context", video)[0] == "ignore"


def test_a_real_call_still_gets_answered():
    assert decide_words("unsure", "Hey buddy, what time is it?")[0] == "answer"
    assert decide_words("context", "Hey buddy, what time is it?")[0] == "answer"
    assert decide_words("context", "turn it down a bit hey buddy")[0] == "answer"
    assert decide_words("unsure", "hey buddy")[0] == "answer"   # then it waits for the question


def test_a_voice_buddy_doesnt_know_is_kept_short_when_careful():
    long = "hey buddy tell me everything you know about the history of the london underground please"
    assert decide_words("unsure", long, known_voice=False, mood=STRICT)[0] == "ignore"
    assert decide_words("unsure", "hey buddy what time is it", known_voice=False, mood=STRICT)[0] == "answer"
    assert decide_words("unsure", "hey buddy what time is it", known_voice=False, mood=QUIET_MODE)[0] == "ignore"
    assert decide_words("unsure", long, known_voice=True, mood=STRICT)[0] == "answer"   # your own voice always works


# ---------- the room's mood ----------
def test_a_minute_of_chat_without_hey_buddy_makes_buddy_careful_for_ten_minutes():
    clock = Clock()
    g = Guard(clock=clock)
    for i in range(500):               # 60 s of audio in 120 ms slices, 40% of it talk
        clock.t += 0.12
        g.feed(0.12, i % 5 < 2)
    assert g.mood().strict and "chatting" in g.mood().why
    clock.t += 9 * 60
    assert g.mood().strict
    clock.t += 2 * 60
    assert not g.mood().strict


def test_talk_that_never_stops_is_taken_for_a_video():
    clock = Clock()
    g = Guard(clock=clock)
    for _ in range(500):
        clock.t += 0.12
        g.feed(0.12, True)
    assert "video" in g.mood().why


def test_a_quiet_room_stays_normal_and_a_real_wake_resets_the_count():
    clock = Clock()
    g = Guard(clock=clock)
    for i in range(500):
        clock.t += 0.12
        g.feed(0.12, i % 10 == 0)      # the odd word: 10%
    assert not g.mood().strict
    g.woke()
    assert g.talk_fraction() == 0


def test_quiet_mode_lasts_as_long_as_asked_and_can_be_ended():
    clock = Clock()
    g = Guard(clock=clock)
    g.quiet_mode(30)
    assert g.mood().manual
    clock.t += 29 * 60
    assert g.mood().manual and "quiet mode" in g.status_text()
    clock.t += 2 * 60
    assert not g.mood().strict
    g.quiet_mode(60)
    assert g.end_quiet() and not g.mood().strict


def test_a_strike_makes_buddy_careful_for_half_an_hour_and_longer_for_more():
    clock = Clock()
    g = Guard(clock=clock)
    g.strike()
    assert g.mood().strict
    clock.t += 31 * 60
    assert not g.mood().strict
    g.strike()                          # a second within four hours: an hour this time
    clock.t += 45 * 60
    assert g.mood().strict


def test_being_stopped_within_seconds_of_an_answer_it_chose_to_give_counts():
    clock = Clock()
    g = Guard(clock=clock)
    g.answering("follow-up")
    clock.t += 3
    assert g.stopped_soon()
    g.answering("wake")                 # you woke it yourself: stopping it isn't its mistake
    clock.t += 1
    assert not g.stopped_soon()


def test_evenings_follow_the_quiet_hours_setting():
    t = datetime(2026, 12, 19, 21, 0).timestamp()
    assert wakeguard.evening(t, 18, 6) and not wakeguard.evening(t, 0, 0)
    assert not wakeguard.evening(datetime(2026, 12, 19, 12, 0).timestamp(), 18, 6)


# ---------- the record ----------
def test_every_decision_is_written_down_and_survives_a_restart(tmp_path):
    log = WakeLog(tmp_path)
    a = log.add(score=0.3, quiet=False, decision="listen_unsure", reason="not sure in a noisy room")
    log.update(a, words="the trains hey body are late", answered=False, why="the words didn't start with hey buddy")
    b = log.add(score=0.9, quiet=True, decision="wake", reason="a clear hey buddy")
    log.update(b, words="hey buddy what time is it", answered=True, why="a clear hey buddy in a quiet room")
    assert log.label(a, False) and not log.label("nope", True)
    again = WakeLog(tmp_path)
    assert again.get(a)["label"] == "not_for_buddy" and again.last_answered()["id"] == b
    assert "a clear hey buddy in a quiet room" in wakeguard.why_text(again.last_answered())
    assert "haven't answered" in wakeguard.why_text(None)


def test_the_log_trims_itself(tmp_path):
    log = WakeLog(tmp_path)
    log.MAX_BYTES, log.KEEP = 2000, 5
    for i in range(40):
        log.add(score=0.2, decision="ignore", reason=f"number {i}")
    assert len(WakeLog(tmp_path)._read_all()) <= 40 and log.path.stat().st_size < 4000


def test_labelled_decisions_replay_through_todays_rules():
    entries = [
        {"score": 0.3, "quiet": False, "words": "the trains on the underground hey body are late", "label": "not_for_buddy",
         "answered": True},
        {"score": 0.9, "quiet": True, "words": "hey buddy what time is it", "label": "for_buddy"},
        {"score": 0.35, "quiet": True, "words": "hey buddy set a timer", "label": "for_buddy"},
    ]
    r = wakeguard.report(entries)
    assert r == {"labelled": 3, "right": 3, "false_answers": 0, "missed_calls": 0}


# ---------- what you say to it ----------
def test_quiet_mode_phrases():
    cases = {"shush, I'm with my dad": 60, "quiet mode for an hour": 60, "shush for 20 minutes": 20,
             "I'm talking to my dad": 60, "be quiet unless I say hey buddy": 60, "stop butting in": 60}
    for said, minutes in cases.items():
        it = intents.match(said, NOW)
        assert it and it.name == "quiet_mode" and it.args["minutes"] == minutes, said
    assert intents.match("keep quiet for the evening", NOW).args["minutes"] is None
    for said, name in {"normal mode": "quiet_end", "back to normal": "quiet_end", "why did you answer that": "wake_why",
                       "not you": "not_for_you", "I wasn't talking to you": "not_for_you",
                       "are you in quiet mode": "quiet_status"}.items():
        assert intents.match(said, NOW).name == name, said


def test_everyday_lines_are_not_taken_for_quiet_mode():
    for said, name in {"off": "off", "shush": "off", "be quiet": "off", "stop": "stop"}.items():
        assert intents.match(said, NOW).name == name
    for said in ("I'm with you", "I'm talking to you", "why did the chicken cross the road", "not yet",
                 "it's not for you to decide", "I am talking about trains", "why did you say 20 degrees"):
        it = intents.match(said, NOW)
        assert it is None or it.name not in ("quiet_mode", "not_for_you", "wake_why", "quiet_end"), said


# ---------- the whole of Buddy ----------
def test_buddy_ignores_the_video_line_but_answers_a_real_one(settings):
    hub, s, ws, spoken = setup(settings, "and the trains on the underground hey body run every two minutes")
    s.wake_id = hub.wakes.add(score=0.3, quiet=False, decision="listen_unsure", reason="not sure in a noisy room")
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 2.5, silent="unsure"))
    assert not spoken
    e = hub.wakes.recent(1)[0]
    assert e["answered"] is False and "middle" in e["why"]
    hub, s, ws, spoken = setup(settings, "Hey buddy, what time is it?")
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5, silent="unsure"))
    assert spoken


def test_a_clear_hey_buddy_mid_sentence_in_a_noisy_room_is_ignored(settings):
    hub, s, ws, spoken = setup(settings, "so we went down to the station and hey buddy said the trains were late")
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 3.0, silent="context", mentioned=True))
    assert not spoken


def test_an_unsure_hit_in_a_noisy_room_listens_silently_and_not_as_mentioned(settings):
    hub, s, ws, spoken = setup(settings, "")

    async def run():
        s._quiet_before = lambda: False
        await s._on_audio(np.zeros(512, np.int16), SimpleNamespace(confident=True, score=0.5), [0.0])
    asyncio.run(run())
    assert s.state == "listening" and s.silent == "unsure" and s.mentioned is False
    assert hub.wakes.recent(1)[0]["decision"] == "listen_unsure"


def test_in_quiet_mode_an_unsure_hit_does_nothing_at_all(settings):
    hub, s, ws, spoken = setup(settings, "")
    hub.guard.quiet_mode(60)

    async def run():
        s._quiet_before = lambda: True
        await s._on_audio(np.zeros(512, np.int16), SimpleNamespace(confident=True, score=0.6), [0.0])
    asyncio.run(run())
    assert s.state == "idle"
    assert hub.wakes.recent(1)[0]["decision"] == "ignore"


def test_when_careful_it_only_keeps_listening_after_a_question(settings):
    hub, s, ws, spoken = setup(settings, "")
    told, asked = Reply("It's sunny.", follow_up=True), Reply("Which day?", follow_up=True)
    assert hub._listen_after(told) and hub._listen_after(asked)
    hub.guard.quiet_mode(30)
    assert not hub._listen_after(told) and hub._listen_after(asked)


def test_stop_and_off_always_work_even_from_a_voice_it_doesnt_know_in_quiet_mode(settings):
    hub, s, ws, spoken = setup(settings, "Hey buddy, stop")
    hub.guard.quiet_mode(60)

    async def stranger(audio):
        return {"name": "", "score": 0.1}
    hub.who_spoke = stranger
    assert hub._always_heard("Hey buddy, stop") and hub._always_heard("off")
    s.wake_id = hub.wakes.add(score=0.9, quiet=True, decision="wake", reason="a clear hey buddy")
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.0))
    assert hub.wakes.recent(1)[0].get("answered") is True


def test_quiet_mode_keeps_out_voices_it_doesnt_know(settings):
    hub, s, ws, spoken = setup(settings, "Hey buddy, what's the weather like tomorrow?")
    hub.guard.quiet_mode(60)

    async def stranger(audio):
        return {"name": "", "score": 0.1}
    hub.who_spoke = stranger
    s.wake_id = hub.wakes.add(score=0.9, quiet=True, decision="wake", reason="a clear hey buddy")
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5))
    assert not spoken and hub.wakes.recent(1)[0]["answered"] is False


def test_being_stopped_straight_after_a_follow_up_answer_is_a_strike(settings):
    hub, s, ws, spoken = setup(settings, "Hey buddy, stop")
    hub.wakes.add(kind="follow-up", decision="follow-up", words="anyway the match was great", answered=True,
                  why="I'd just answered you")
    hub.guard.answering("follow-up")
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.0))
    assert hub.guard.mood().strict
    assert any(e.get("label") == "not_for_buddy" for e in hub.wakes.recent(5))


def test_not_you_says_sorry_marks_the_mistake_and_makes_buddy_careful(settings):
    hub, s, ws, spoken = setup(settings, "")
    hub.wakes.add(kind="follow-up", decision="follow-up", words="did you see the match", answered=True, why="x")
    reply = asyncio.run(hub.brain.handle("not you", hub.conv))
    assert reply.intent == "not_for_you" and "sorry" in reply.text.lower() and not reply.follow_up
    assert hub.guard.mood().strict and hub.wakes.last_answered()["label"] == "not_for_buddy"


def test_why_did_you_answer_that_tells_the_reason(settings):
    hub, s, ws, spoken = setup(settings, "")
    w = hub.wakes.add(score=0.9, quiet=True, decision="wake", reason="a clear hey buddy (0.90) in a quiet room")
    hub.wakes.update(w, words="what time is it", answered=True, why="a clear hey buddy (0.90) in a quiet room")
    reply = asyncio.run(hub.brain.handle("why did you answer that", hub.conv))
    assert "quiet room" in reply.text and "what time is it" in reply.text
