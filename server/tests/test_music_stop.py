"""While music plays, "stop" and "off" mean the music (Dec 2026: "if it's playing music and I say stop or off it should
infer that I'm talking about the music"). And a short music command in their own voice works without "hey buddy"."""
import asyncio

import numpy as np
import pytest

from buddy import intents, macmedia
from tests.test_listen_fixes import voice
from tests.test_quiet_wake import setup


def run(coro):
    return asyncio.run(coro)


class FakeMusic:
    def __init__(self, active=True):
        self.active = active
        self.paused = 0

    def pause(self):
        self.paused += 1
        self.active = False
        return ""


def with_music(hub, active=True):
    hub.music = hub.brain.music = FakeMusic(active)
    return hub.music


@pytest.mark.parametrize("said", [
    "stop", "Stop it.", "pause", "turn the jazz off", "turn the radio music off too", "kill it", "that's enough",
    "Hey buddy, stop.", "turn it off", "no, it's fine, off", "cut it",
])
def test_these_stop_the_music_while_it_plays(said):
    assert intents.halts_music(said), said


@pytest.mark.parametrize("said", [
    "stop talking", "turn off my alarm", "don't stop", "why did you stop the music", "off to school now",
    "turn the lights off", "stop the timer", "is it off", "sci-fi mode off", "stop searching",
])
def test_these_dont(said):
    assert not intents.halts_music(said), said


@pytest.mark.parametrize("said", ["turn the radio music off too", "kill it", "that's enough"])
def test_said_over_music_it_stops_the_music_at_once_without_claude(settings, said):
    hub, s, ws, spoken = setup(settings, said)
    music = with_music(hub)
    r = run(hub.brain.handle(said, hub.conv))
    assert music.paused >= 1 and r.text == "" and r.intent in ("music", "off")  # "that's enough" was already off


def test_off_over_music_stops_it_and_goes_quiet(settings):
    hub, s, ws, spoken = setup(settings, "")
    music = with_music(hub)
    r = run(hub.brain.handle("No thanks, okay, off.", hub.conv))
    assert r.intent == "off" and music.paused >= 1


def test_with_no_music_stop_talking_is_still_just_stop(settings):
    hub, s, ws, spoken = setup(settings, "")
    with_music(hub, active=False)
    assert run(hub.brain.handle("kill it", hub.conv)).intent != "music"


# ---------- over the music, without "hey buddy" ----------
def test_your_voice_saying_stop_over_the_music_stops_it(settings):
    hub, s, ws, spoken = setup(settings, "Stop.")
    music = with_music(hub)
    voice(hub, "wells")
    run(hub.process_audio(s, np.zeros(16000, np.int16), 0.6, silent="remote"))
    assert music.paused >= 1 and any(e["event"] == "music_remote" for e in hub.log)


def test_someone_else_saying_stop_or_a_lyric_doesnt(settings):
    for who in ("", None):
        hub, s, ws, spoken = setup(settings, "Stop.")
        music = with_music(hub)
        voice(hub, who)
        run(hub.process_audio(s, np.zeros(16000, np.int16), 0.6, silent="remote"))
        assert music.paused == 0 and s.state == "idle" and not spoken


def test_your_voice_chatting_over_the_music_is_left_alone(settings):
    hub, s, ws, spoken = setup(settings, "I think we should go to the shops after this.")
    music = with_music(hub)
    voice(hub, "wells")
    run(hub.process_audio(s, np.zeros(16000, np.int16), 2.0, silent="remote"))
    assert music.paused == 0 and s.state == "idle" and not spoken


def test_an_unsure_hey_buddy_off_over_music_in_your_voice_works(settings):
    """It used to be dropped: over music only words with "hey buddy" counted, and "off" had none."""
    hub, s, ws, spoken = setup(settings, "Off.")
    music = with_music(hub)
    voice(hub, "wells")
    run(hub.process_audio(s, np.zeros(16000, np.int16), 0.6, silent="unsure"))
    assert music.paused >= 1


def test_music_commands_are_short_things_for_the_music(settings):
    hub, s, ws, spoken = setup(settings, "")
    for said in ("next", "skip this song", "turn it down", "pause", "off"):
        assert hub._music_command(said), said
    for said in ("what's the weather", "tell me a joke", "I love this song so much"):
        assert not hub._music_command(said), said


def test_quiet_checks_over_music_are_limited(settings):
    hub, s, ws, spoken = setup(settings, "")
    assert s._remote_allowed(100.0) and not s._remote_allowed(101.0) and s._remote_allowed(104.0)


def test_spotify_playing_isnt_a_video():
    out = ('   pid 812(Spotify): [0x0001] 00:01:00 PreventUserIdleDisplaySleep named: "Video Wake Lock"\n'
           '   pid 90(Google Chrome): [0x0002] 00:00:30 PreventUserIdleDisplaySleep named: "Video Wake Lock"\n')
    assert macmedia.video_in(out) == "Google Chrome"
    assert macmedia.video_in(out.splitlines()[0]) == ""
