"""Listening, after the 20 Dec 2026 morning when it took about eight goes to get Buddy's attention:

* a quiet "hey buddy" and a pause timed out as "nobody said anything" (the check listened like a TV check);
* the owner's own voice with words too quiet to write down was thrown away;
* a second try four seconds after the first was dropped ("too many checks") in a quiet room;
* the start sound played twice, very quickly;
* and nothing recorded that any of it had gone wrong.
Also: after an answer that asked nothing, Buddy listens quietly (no light) for the same voice carrying on.
"""
import asyncio
import time

import numpy as np
import pytest

from buddy import intents, wakeguard
from buddy.wakeguard import WakeLog
from tests.test_quiet_wake import setup


def run(coro):
    return asyncio.run(coro)


def voice(hub, name):
    async def who(audio):
        return {"name": name, "score": 0.9} if name else {"name": "", "score": 0.2}
    hub.who_spoke = who


# ---------- "hey buggy" ----------
@pytest.mark.parametrize("heard", ["Hey buggy, what time is it?", "Hi bubby", "okay puddy what's the weather"])
def test_common_mishearings_of_hey_buddy_count(heard):
    assert intents.has_wake(heard)
    assert wakeguard.wake_position(heard) == "start"


def test_buggy_on_its_own_isnt_a_wake_word():
    assert not intents.has_wake("the code is buggy")


# ---------- the start sound once ----------
def test_the_start_sound_never_plays_twice_in_a_row(settings):
    hub, s, ws, spoken = setup(settings, "")
    played = []

    async def play_sound(pcm):
        played.append(len(pcm))
    s.play_sound = play_sound
    run(s.wake_sound())
    run(s.wake_sound())  # the check, then the proper listen: the same "hey buddy"
    assert len(played) == 1
    s.state = "idle"  # Buddy went back to sleep...
    s.wake_sound_played_at = time.time() - 3
    run(s.wake_sound())  # ...so a new "hey buddy" a few seconds later still gets its sound
    assert len(played) == 2


def test_the_start_sound_plays_once_for_one_hey_buddy_however_long_the_check_takes(settings):
    """20 Dec 2026, still twice sometimes: an unsure "hey buddy" got its sound, its words were checked (2 to 3 s,
    past the 2 s gap), and once sure it got the sound again."""
    hub, s, ws, spoken = setup(settings, "")
    played = []

    async def play_sound(pcm):
        played.append(len(pcm))
    s.play_sound = play_sound
    s.idle_at = time.time() - 60  # asleep for a minute before it
    run(s.wake_sound_once())  # unsure, in a room that isn't quiet: the sound, then a quiet check
    s.state = "listening"
    s.state = "thinking"
    s.wake_sound_played_at = time.time() - 2.8  # the check took 2.8 s
    run(s.wake_sound())  # it was "hey buddy" after all: no second sound
    assert len(played) == 1
    s.state = "idle"
    run(s.wake_sound())  # a new "hey buddy" later on gets its own
    assert len(played) == 2


# ---------- a second try in a quiet room ----------
def test_a_quick_second_try_in_a_quiet_room_is_checked(settings):
    hub, s, ws, spoken = setup(settings, "")
    now = time.time()
    s.verify_times.append(now - 3)
    assert s._verify_allowed(now, quiet=True)
    assert not s._verify_allowed(now, quiet=False)  # with the TV on, the gap still applies


def test_the_quiet_check_listens_as_gently_as_a_real_listen(settings):
    hub, s, ws, spoken = setup(settings, "")
    run(s.start_listening(silent="wake", earcon=False))
    assert s.endpointer.on <= 0.3  # was 0.5: "hey buddy", a pause, then a quiet question never started
    run(s.start_listening(silent="unsure", earcon=False))
    assert s.endpointer.on == 0.5  # an unsure one in a noisy room still needs a clear voice


# ---------- your voice, words too quiet to write down ----------
def test_a_known_voice_with_no_words_after_hey_buddy_is_listened_to(settings):
    hub, s, ws, spoken = setup(settings, "")
    voice(hub, "Alex")
    s.wake_id = wid = hub.wakes.add(kind="wake", decision="listen_wake", score=0.6)
    run(hub.process_audio(s, np.zeros(32000, np.int16), 1.0, silent="wake"))
    e = hub.wakes.get(wid)
    assert e["answered"] and "your voice" in e["why"]
    assert s.state == "listening"


def test_an_unknown_voice_with_no_words_is_still_let_go(settings):
    hub, s, ws, spoken = setup(settings, "")
    voice(hub, "")
    s.wake_id = wid = hub.wakes.add(kind="wake", decision="listen_wake", score=0.6)
    run(hub.process_audio(s, np.zeros(32000, np.int16), 1.0, silent="wake"))
    assert not hub.wakes.get(wid).get("answered")
    assert s.state != "listening" and not spoken


# ---------- counting the misses ----------
def test_tries_just_before_an_answer_are_marked_as_missed(tmp_path):
    log = WakeLog(tmp_path)
    now = time.time()
    first = log.add(t=now - 20, kind="wake", decision="listen_wake", answered=False)
    friend = log.add(t=now - 15, kind="wake", decision="listen_wake", answered=False, known_voice=False)
    old = log.add(t=now - 300, kind="wake", decision="listen_wake", answered=False)
    soft = log.add(t=now - 10, kind="soft", decision="soft", answered=False)
    hit = log.add(t=now, kind="wake", decision="listen_wake")
    log.update(hit, answered=True, known_voice=True)
    assert log.get(first).get("missed")
    assert not log.get(friend).get("missed") and not log.get(old).get("missed") and not log.get(soft).get("missed")
    assert [e["id"] for e in WakeLog(tmp_path).missed(now - 3600)] == [first]  # kept on disk


def test_the_wakes_page_counts_todays_misses(settings):
    from fastapi.testclient import TestClient
    from buddy.main import create_app
    app = create_app(settings)
    with TestClient(app) as c:
        hub = app.state.hub
        now = time.time()
        hub.wakes.add(t=now - 5, kind="wake", decision="listen_wake", answered=False)
        hit = hub.wakes.add(t=now, kind="wake", decision="listen_wake")
        hub.wakes.update(hit, answered=True, known_voice=True)
        assert c.get("/api/wakes").json()["missed_today"] == 1


# ---------- soft listening after an answer ----------
def soft_setup(settings, heard, who):
    hub, s, ws, spoken = setup(settings, heard)
    voice(hub, who)
    hub.conv.add("user", "tell me about black holes", speaker="Alex")
    hub.conv.add("assistant", "They're very dense. Want me to go into the details?")
    hub.conv.last_reply = "They're very dense. Want me to go into the details?"
    answered = []

    async def respond(sess, text, judge=None, **kw):
        # (the real one drops the answer, unsaid, when the "was that for me?" check running alongside says no)
        if judge is None or await judge:
            answered.append(text)
    hub.respond = respond
    return hub, s, answered


def test_the_same_voice_saying_yes_is_answered(settings):
    hub, s, answered = soft_setup(settings, "yes please", "Alex")
    run(hub.process_audio(s, np.zeros(16000, np.int16), 0.6, silent="soft"))
    assert answered == ["yes please"]
    assert hub.wakes.recent(1)[0]["kind"] == "soft" and hub.wakes.recent(1)[0]["answered"]


def test_a_friend_talking_back_is_left_alone(settings):
    hub, s, answered = soft_setup(settings, "no way, that's mad, did you see the match", "Sam")
    run(hub.process_audio(s, np.zeros(16000, np.int16), 1.5, silent="soft"))
    assert answered == [] and "different voice" in hub.wakes.recent(1)[0]["why"]


def test_the_same_voice_chatting_to_someone_else_is_left_alone(settings):
    hub, s, answered = soft_setup(settings, "haha yeah I know, she said that yesterday", "Alex")
    run(hub.process_audio(s, np.zeros(16000, np.int16), 1.5, silent="soft"))
    assert answered == []


def test_a_clear_request_in_the_same_voice_is_answered(settings):
    hub, s, answered = soft_setup(settings, "what about neutron stars", "Alex")
    run(hub.process_audio(s, np.zeros(16000, np.int16), 1.0, silent="soft"))
    assert answered == ["what about neutron stars"]


def test_soft_listening_keeps_the_light_off(settings):
    hub, s, ws, spoken = setup(settings, "")
    run(s.listen_softly())
    states = [m.get("state") for m in ws.sent if isinstance(m, dict) and m.get("type") == "state"]
    assert s.follow_up == "soft" and s.silent == "soft" and states and states[-1] == "idle"


# ---------- found in the 20 Dec afternoon log ----------
@pytest.mark.parametrize("said", ["Bodies bodies.", "Body.", "It's Buddy.", "Sam Sam"])
def test_mishearings_of_buddy_are_never_saved_as_a_person(said):
    # Room talk heard as "Body, bodies, bodies" became a new voice called "Bodies Bodies", which then matched
    # better than the owner's own voice.
    assert intents.name_answer(said) is None


@pytest.mark.parametrize("said, name", [("It's Sam.", "Sam"), ("I'm Sam Jones", "Sam Jones"), ("Bodhan", "Bodhan")])
def test_real_names_still_count(said, name):
    assert intents.name_answer(said) == name


def test_an_answer_dropped_by_the_check_is_not_counted_as_answered(settings):
    # The check that runs alongside the answer said "not for me" and nothing was said, but /wakes still showed the
    # wake as answered: the false-answer and miss counts were wrong.
    hub, s, ws, spoken = setup(settings, "")
    text = "Hey buddy, she said the trip to the coast was lovely and the hotel had a pool"
    wid = hub.wakes.add(kind="context", decision="listen_context", score=0.85)
    hub.wakes.update(wid, words=text, answered=True, known_voice=True)

    async def go():
        async def no():
            return False
        await hub.respond(s, text, judge=asyncio.create_task(no()))
    run(go())
    assert not spoken
    e = hub.wakes.get(wid)
    assert e["answered"] is False and "not for me" in e["why"]


# ---------- turn-on sound 1 (their recording) or 2 (the original) ----------
def test_turn_on_sound_1_is_their_recording_and_2_the_original(settings):
    from buddy.mouth import WAKE_SOUND
    hub, s, ws, spoken = setup(settings, "")
    assert settings["wake_sound"] == 1  # theirs is the default
    assert s.wake_pcm() == WAKE_SOUND  # no recording saved: the original, never silence
    own = (np.sin(np.arange(4000) / 5) * 9000).astype("<i2").tobytes()
    (settings.data_dir / "sounds").mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "sounds" / "wake1.pcm").write_bytes(own)
    assert s.wake_pcm() == own
    settings.update({"wake_sound": "2"})  # chosen on Buddy's page
    assert settings["wake_sound"] == 2 and s.wake_pcm() == WAKE_SOUND
    played = []

    async def play_sound(pcm):
        played.append(pcm)
    s.play_sound = play_sound
    settings.update({"wake_sound": 1})
    run(s.wake_sound())
    assert played == [own]


def test_buddy_can_switch_the_turn_on_sound_itself(settings):
    from buddy import tuning
    kind, rng, _ = tuning.SETTABLE["wake_sound"]
    assert kind == "int" and rng == (1, 2)
