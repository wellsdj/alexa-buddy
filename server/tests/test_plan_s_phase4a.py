"""Plan S phase 4a/4b: the sound language, and the instant "I heard you" when an answer will take a moment."""
from __future__ import annotations

import asyncio

import numpy as np
from fastapi.testclient import TestClient

from buddy import soundset
from buddy.main import create_app


def run(c):
    return asyncio.run(c)


def test_three_sets_with_all_four_cues_exist():
    assert {"glass", "ship", "calm"} <= set(soundset.sets())
    for name in ("glass", "ship", "calm"):
        for cue in soundset.CUES:
            raw = soundset.pcm(name, cue)
            assert raw and len(raw) % 2 == 0


def test_cues_are_short_quiet_and_start_and_end_silently():
    for name in ("glass", "ship", "calm"):
        for cue in soundset.CUES:
            x = np.frombuffer(soundset.pcm(name, cue), dtype="<i2") / 32768
            assert len(x) / 16000 <= 1.3  # fits the board's speaker buffer (LIMITS.md)
            assert abs(x).max() < 0.4  # well under the voice
            assert abs(x[0]) < 0.01 and abs(x[-1]) < 0.01  # no click
    # the two-note cues really are different shapes: done rises, error falls
    def pitch(cue, part):
        x = np.frombuffer(soundset.pcm("calm", cue), dtype="<i2").astype(float)
        h = len(x) // 2
        seg = x[:h] if part == 0 else x[h:]
        spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
        return np.argmax(spec) / len(seg) * 16000
    assert pitch("done", 1) > pitch("done", 0) and pitch("error", 1) < pitch("error", 0)


def test_nothing_odd_is_read_for_an_odd_name():
    assert soundset.pcm("../../etc", "done") == b"" and soundset.pcm("calm", "../x") == b"" and soundset.wav("zzz", "done") == b""


def test_wav_is_a_real_wav_file():
    w = soundset.wav("ship", "done")
    assert w[:4] == b"RIFF" and b"WAVE" in w[:12]


def test_the_sounds_page_and_files(settings, apis, claude):
    app = create_app(settings=settings) if "settings" in create_app.__code__.co_varnames else create_app()
    c = TestClient(app)
    assert c.get("/sounds").status_code == 200
    r = c.get("/api/sound_files/ship/done.wav")
    assert r.status_code == 200 and r.content[:4] == b"RIFF" and r.headers["content-type"].startswith("audio/")
    assert c.get("/api/sound_files/nope/done.wav").status_code == 404
    assert c.get("/api/sound_files/ship/nope.wav").status_code == 404
    assert c.get("/api/sound_files").json()["current"] == "off"


def test_choosing_a_set_is_a_setting_and_it_starts_off(settings):
    assert settings["sound_set"] == "off"
    settings.update({"sound_set": "ship"})
    assert settings["sound_set"] == "ship"
    settings.update({"sound_set": "../../x"})  # not a set: nothing is read or played for it
    assert soundset.pcm(settings["sound_set"], "done") == b""


# ---------- 4b: it says it heard you within about 300 ms, when the answer will take a moment ----------
def _turn(settings, delay, sound_set="ship", **settings_extra):
    from buddy import hub as hubmod
    from buddy.brain import Reply
    from tests.test_quiet_wake import setup
    settings.update({"sound_set": sound_set, **settings_extra})
    hub, s, ws, spoken = setup(settings, "")
    played = []

    async def play_sound(pcm):
        played.append(len(pcm))
    s.play_sound = play_sound
    s.state = "thinking"  # (as it is while a real turn is worked on)

    async def handle(text, conv, ctx=None):
        await asyncio.sleep(delay)
        return Reply("It is done.", intent="llm")
    hub.brain.handle = handle
    return hub, s, played, hubmod


def test_a_slow_answer_gets_a_tick_then_a_hum_and_no_more_than_that(settings, monkeypatch):
    hub, s, played, hubmod = _turn(settings, 1.0)
    monkeypatch.setattr(hubmod, "ACK_AFTER_S", 0.1)
    monkeypatch.setattr(hubmod, "HUM_AFTER_S", 0.3)
    monkeypatch.setattr(hubmod, "HUM_EVERY_S", 0.3)
    run(hub.respond(s, "what is the capital of Australia"))
    tick, hum = len(soundset.pcm("ship", "got_it")), len(soundset.pcm("ship", "thinking"))
    assert played[0] == tick and hum in played[1:] and played.count(tick) == 1


def test_a_quick_answer_gets_no_sound_at_all(settings, monkeypatch):
    hub, s, played, hubmod = _turn(settings, 0.0)
    monkeypatch.setattr(hubmod, "ACK_AFTER_S", 0.3)
    run(hub.respond(s, "what is the capital of Australia"))
    assert played == []


def test_with_no_set_chosen_nothing_changes(settings, monkeypatch):
    hub, s, played, hubmod = _turn(settings, 0.5, sound_set="off")
    monkeypatch.setattr(hubmod, "ACK_AFTER_S", 0.05)
    monkeypatch.setattr(hubmod, "HUM_AFTER_S", 0.1)
    run(hub.respond(s, "what is the capital of Australia"))
    assert played == []


def test_no_cues_over_music_or_in_the_quiet_evening(settings, monkeypatch):
    hub, s, played, hubmod = _turn(settings, 0.5)
    monkeypatch.setattr(hubmod, "ACK_AFTER_S", 0.05)
    monkeypatch.setattr(s, "music_on", lambda: True)
    run(hub.respond(s, "what is the capital of Australia"))
    assert played == []
    hub, s, played, hubmod = _turn(settings, 0.5)
    monkeypatch.setattr(hubmod, "ACK_AFTER_S", 0.05)
    monkeypatch.setattr(s, "evening_quiet", lambda: True)
    run(hub.respond(s, "what is the capital of Australia"))
    assert played == []


def test_a_failure_gets_the_falling_pair(settings):
    from buddy.brain import Reply
    hub, s, played, hubmod = _turn(settings, 0.0)

    async def handle(text, conv, ctx=None):
        return Reply("Sorry, that didn't work.", intent="error")
    hub.brain.handle = handle
    run(hub.respond(s, "what is the capital of Australia"))
    assert played == [len(soundset.pcm("ship", "error"))]
