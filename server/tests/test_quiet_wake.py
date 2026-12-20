"""A quiet "hey buddy": it must be checked and answered, and a quiet voice afterwards must still count."""
import asyncio
import re

import numpy as np

from buddy.hub import Hub, Session
from buddy.vad import Endpointer
from tests.test_alarm_pause import FakeWS
from tests.fakes import FakeAPIs, FakeSTT


def setup(settings, heard):
    apis = FakeAPIs()
    apis.transcripts = [heard]
    settings.update({"stream_replies": False})  # these tests catch what's said through speak()
    hub = Hub(settings, stt=FakeSTT(apis))
    ws = FakeWS()
    s = Session(hub, ws, "device", "esp32")
    hub.sessions = {s.id: s}
    spoken = []

    async def speak(text, then_listen=False):
        spoken.append(text)

    s.speak = speak
    return hub, s, ws, spoken


def test_a_soft_hey_buddy_that_checks_out_gets_answered(settings):
    # This used to crash (a missing line in hub.py), so nothing happened at all.
    hub, s, ws, spoken = setup(settings, "Hey buddy, what time is it?")
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5, silent="wake"))
    assert spoken and re.search(r"\d( AM| PM|:)", spoken[0])  # it said the time
    assert any(e["event"] == "wake_verified" for e in hub.log)


def test_a_soft_hey_buddy_on_its_own_waits_for_the_question(settings):
    hub, s, ws, spoken = setup(settings, "Hey buddy")
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.0, silent="wake"))
    assert s.state == "listening" and not spoken


def test_a_quiet_voice_counts_after_the_wake_word():
    quiet = [0.38] * 20 + [0.05] * 30  # a soft voice, then a pause
    strict = Endpointer(silence_ms=800, no_speech_s=6.0, on=0.5, off=0.35)
    gentle = Endpointer(silence_ms=800, no_speech_s=6.0, on=0.3, off=0.25)
    assert strict.update(quiet) is None and not strict.started  # the old way: never noticed, then 6 s timeout
    assert gentle.update(quiet) == "end" and gentle.speech_seconds > 0.5
    assert strict.peak == 0.38  # the Activity log shows how close it came


def test_listening_uses_the_gentler_setting_but_silent_checks_dont(settings):
    hub, s, ws, spoken = setup(settings, "")
    asyncio.run(s.start_listening(earcon=False))
    assert s.endpointer.on == 0.3
    asyncio.run(s.start_listening(silent="room", earcon=False))
    assert s.endpointer.on == 0.5


def listen(hub, s, chunks, woken=False):
    """Feed the listening session one 32 ms chunk per speech score."""
    async def run():
        await s.start_listening(earcon=False)
        s.woken = woken
        for p in chunks:
            await s._on_audio(np.full(512, 300, np.int16), None, [p])
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.2)
    asyncio.run(run())


def test_words_are_written_down_at_the_first_pause(settings):
    hub, s, ws, spoken = setup(settings, "what time is it")
    listen(hub, s, [0.9] * 30 + [0.05] * 25)  # talk, then stop
    assert len(hub.stt.apis.stt_requests) == 1  # the early one was used: no second go
    assert spoken and re.search(r"\d( AM| PM|:)", spoken[0])


def test_carrying_on_after_a_pause_throws_the_early_words_away(settings):
    hub, s, ws, spoken = setup(settings, "what time")
    hub.stt.apis.transcripts.append("what time is it")
    listen(hub, s, [0.9] * 20 + [0.05] * 10 + [0.9] * 20 + [0.05] * 25)  # a pause mid-sentence
    assert spoken and re.search(r"\d( AM| PM|:)", spoken[0])  # the whole sentence was answered, not "what time"


def sounds(ws):
    """The sound effects sent to the board: the size of each one."""
    out, size = [], None
    for m in ws.sent:
        if m["type"] == "audio_start" and m.get("text") == "":
            size = 0
        elif m["type"] == "audio_end" and size is not None:
            out.append(m["bytes"])
            size = None
    return out


def test_a_clear_hey_buddy_plays_the_wake_sound_but_a_follow_up_doesnt(settings):
    from buddy.hub import WAKE_SOUND
    from types import SimpleNamespace
    hub, s, ws, spoken = setup(settings, "")

    async def run():
        s._quiet_before = lambda: True
        await s._on_audio(np.zeros(512, np.int16), SimpleNamespace(confident=True, score=0.9), [0.0])
        await asyncio.sleep(0.05)
        first = sounds(ws)
        s.state = "idle"
        await s.start_listening(earcon=True, no_speech_s=5.0)  # listening again after a question
        await asyncio.sleep(0.05)
        return first, sounds(ws)

    first, after = asyncio.run(run())
    assert first == [len(WAKE_SOUND)] and after == first


def test_saying_nothing_plays_the_nothing_heard_sound(settings):
    from buddy.hub import NOTHING_SOUND
    hub, s, ws, spoken = setup(settings, "")
    listen(hub, s, [0.0] * int(6.2 / 0.032), woken=True)  # "hey buddy", then 6 s of silence
    assert sounds(ws) == [len(NOTHING_SOUND)] and s.state == "idle"


def test_no_sound_when_a_follow_up_listen_hears_nothing(settings):
    hub, s, ws, spoken = setup(settings, "")
    listen(hub, s, [0.0] * int(6.2 / 0.032), woken=False)  # listening after Buddy asked something
    assert sounds(ws) == []


def test_no_wake_sound_when_cutting_in_while_buddy_talks(settings):
    from types import SimpleNamespace
    hub, s, ws, spoken = setup(settings, "")

    async def run():
        s.state = "speaking"
        await s._on_audio(np.zeros(512, np.int16), SimpleNamespace(confident=True, score=0.9), [0.0])
        await asyncio.sleep(0.05)
    asyncio.run(run())
    assert sounds(ws) == [] and s.state == "listening"


def test_sound_effects_can_be_switched_off(settings):
    hub, s, ws, spoken = setup(settings, "")
    settings.update({"sound_effects": False})
    listen(hub, s, [0.0] * int(6.2 / 0.032), woken=True)
    assert sounds(ws) == []


def test_room_noise_doesnt_keep_it_listening_after_you_stop():
    talk_then_noise = [0.9] * 20 + [0.32] * 40  # a fan or the radio, a bit speech-like
    ep = Endpointer(silence_ms=600, no_speech_s=6.0, on=0.3)
    assert ep.update(talk_then_noise) == "end"  # ends after 0.6 s, not when the noise stops


def test_a_false_cut_in_carries_on_instead_of_the_nothing_sound(settings):
    from types import SimpleNamespace
    hub, s, ws, spoken = setup(settings, "")

    async def run():
        s.state = "speaking"
        s.speaking_text, s.speak_started, s.speak_total_s = "First bit. Second bit is here.", None, 0.0
        await s._on_audio(np.zeros(512, np.int16), SimpleNamespace(confident=True, score=0.9), [0.0])
        for _ in range(int(6.2 / 0.032)):  # then nobody says anything
            await s._on_audio(np.zeros(512, np.int16), None, [0.0])
        await asyncio.sleep(0.2)
    asyncio.run(run())
    assert sounds(ws) == []
    assert spoken == ["First bit. Second bit is here."]


def test_buddy_saying_its_own_name_doesnt_interrupt_it(settings):
    from types import SimpleNamespace
    hub, s, ws, spoken = setup(settings, "")

    async def run():
        s.state = "speaking"
        s.speaking_text, s.speak_started, s.speak_total_s = "I'm Buddy, nice to meet you.", None, 0.0
        await s._on_audio(np.zeros(512, np.int16), SimpleNamespace(confident=True, score=0.9), [0.0])
    asyncio.run(run())
    assert s.state == "speaking"


def test_hey_buddy_mid_answer_interrupts_and_carry_on_resumes(settings):
    from types import SimpleNamespace
    hub, s, ws, spoken = setup(settings, "carry on")

    async def run():
        s.state = "speaking"
        s.speaking_text, s.speak_started, s.speak_total_s = "Paris is lovely. The tower is tall.", None, 0.0
        await s._on_audio(np.zeros(512, np.int16), SimpleNamespace(confident=True, score=0.9), [0.0])
        assert s.state == "listening"
        await hub.process_audio(s, np.zeros(32000, np.int16), 1.0)
    asyncio.run(run())
    assert spoken[-1] == "Paris is lovely. The tower is tall."


def test_the_chime_doesnt_count_as_a_reply():
    from buddy.vad import Endpointer
    ep = Endpointer(silence_ms=600, no_speech_s=8.0, on=0.3, ignore_s=0.35)
    assert ep.update([0.9] * 10 + [0.0] * 30) is None and not ep.started


def test_the_wake_sound_isnt_taken_for_you_talking(settings):
    hub, s, ws, spoken = setup(settings, "")

    async def run():
        await s.start_listening(earcon=False)
        await s.wake_sound()
        n = int(1.5 / 0.032)  # the sound effect, loud and speech-like, for 1.5 s
        return s.endpointer.update([0.9] * n)
    assert asyncio.run(run()) is None and not s.endpointer.started


def test_a_quick_question_said_over_the_chime_still_counts():
    from buddy.vad import Endpointer
    ep = Endpointer(silence_ms=600, no_speech_s=6.0, on=0.3, ignore_s=1.9)
    talk = [0.9] * 35 + [0.05] * 50  # "what time is it" during the chime, then quiet
    assert ep.update(talk) == "end"


def test_old_settings_are_moved_on_to_listening_only_after_a_question(tmp_path):
    # Plan A (Buddy 2): listening after every answer made Buddy answer the family's chat; now only after a question.
    import json
    from buddy.config import Settings
    (tmp_path / "settings.json").write_text(json.dumps({"follow_up": "questions", "barge_in": True}))
    s = Settings(tmp_path)
    assert s["follow_up"] == "questions" and s["barge_in"] is False
    (tmp_path / "settings.json").write_text(json.dumps({"settings_version": 5, "follow_up": "always"}))
    assert Settings(tmp_path)["follow_up"] == "questions"


def _count_wake_sounds(s):
    played = []

    async def wake_sound():
        played.append(1)
    s.wake_sound = wake_sound
    return played


def test_an_unsure_hey_buddy_still_makes_the_wake_noise_once_the_words_confirm_it(settings):
    """Dec 2026: "after 6 there are no sound effects". In the evening "hey buddy" scored under "sure", so Buddy
    listened in silence and answered with no wake noise."""
    hub, s, ws, spoken = setup(settings, "Hey buddy, what time is it?")
    played = _count_wake_sounds(s)
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5, silent="wake"))
    assert played == [1] and spoken
    hub, s, ws, spoken = setup(settings, "So anyway, hey buddy, what time is it?")
    played = _count_wake_sounds(s)
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 2.5, silent="context", mentioned=True))
    assert played == [1] and spoken


def test_words_that_were_not_for_buddy_make_no_noise(settings):
    hub, s, ws, spoken = setup(settings, "I'll put the kettle on then.")
    played = _count_wake_sounds(s)
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5, silent="wake"))
    assert played == [] and not spoken


def test_after_six_there_is_no_wake_noise_and_no_didnt_hear_you_noise(settings):
    """Dec 2026: "no hey buddy wake up sound and no no-answer sound after 6". Other sounds are untouched."""
    from datetime import datetime
    hub, s, ws, spoken = setup(settings, "")
    played = []

    async def play_sound(pcm):
        played.append(len(pcm))
    s.play_sound = play_sound
    settings.update({"evening_quiet_from": 18, "evening_quiet_until": 6})  # the real defaults
    for hour, quiet in ((17, False), (18, True), (23, True), (2, True), (6, False), (12, False)):
        hub.brain.now = lambda hour=hour: datetime(2026, 12, 7, hour, 30)
        played.clear()
        s.wake_sound_played_at = 0.0  # (the start sound never plays twice within 2 s: these are hours apart)
        asyncio.run(s.wake_sound())
        asyncio.run(s.earcon("nospeech"))
        assert (played == []) is quiet, hour
    settings.update({"evening_quiet_from": 0, "evening_quiet_until": 0})  # switched off: sounds all day
    hub.brain.now = lambda: datetime(2026, 12, 7, 21, 0)
    played.clear()
    s.wake_sound_played_at = 0.0
    asyncio.run(s.wake_sound())
    assert len(played) == 1
