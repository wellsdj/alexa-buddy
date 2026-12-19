"""Saying "off" makes Buddy go quiet AND stops the music, which used to carry on (check-up, 16 Dec)."""
import asyncio

from tests.test_quiet_wake import setup


class FakeMusic:
    def __init__(self, active):
        self.active = active
        self.paused = 0

    def pause(self):
        self.paused += 1
        self.active = False
        return ""


def test_off_stops_the_music_too(settings):
    hub, s, ws, spoken = setup(settings, "")
    hub.music = FakeMusic(active=True)
    asyncio.run(hub.apply_action(s, {"type": "sleep"}))
    assert hub.music.paused == 1 and not hub.awake


def test_off_with_no_music_playing_is_just_quiet(settings):
    hub, s, ws, spoken = setup(settings, "")
    hub.music = FakeMusic(active=False)
    asyncio.run(hub.apply_action(s, {"type": "sleep"}))
    assert hub.music.paused == 0 and not hub.awake


def test_off_works_with_no_music_player_at_all(settings):
    hub, s, ws, spoken = setup(settings, "")
    hub.music = None
    asyncio.run(hub.apply_action(s, {"type": "sleep"}))
    assert not hub.awake
