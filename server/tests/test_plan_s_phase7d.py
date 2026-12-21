"""Plan S 7d: what Wells found when testing: the song that starts late, the wrong song of the same name, music over the
mic, alarms cutting Buddy off, the alarm sounds, and the short replies while music plays."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime

import numpy as np

from buddy import intents
from buddy.spotify import Spotify
from buddy.taste_rank import Plays, choose

NOW = datetime(2026, 12, 21, 12, 0)


def song(uri, name, artist, pop=0):
    return {"uri": uri, "name": name, "artists": [{"name": artist}], "popularity": pop}


# ---- which song did they mean ----
def test_the_song_they_know_wins_over_the_top_search_result(tmp_path):
    plays = Plays(tmp_path / "p.json")
    plays.add("u2")
    stranger, theirs = song("u1", "Space and Time", "Nobody", 60), song("u2", "Space and Time", "Lincoln", 30)
    top, ask = choose([stranger, theirs], {}, set(), plays, {"lincoln"})
    assert top["uri"] == "u2" and ask is None
    top, _ = choose([stranger, theirs], {"u2": 0.9}, set(), None, set())  # or it is in their top songs
    assert top["uri"] == "u2"
    top, _ = choose([stranger, theirs], {}, {"u2"}, None, set())  # or they liked it
    assert top["uri"] == "u2"


def test_two_equally_likely_songs_are_asked_about_not_guessed():
    a, b = song("u1", "Space and Time", "Ann", 40), song("u2", "Space and Time", "Bea", 41)
    top, ask = choose([a, b], {}, set(), None, set())
    assert top and ask and {top["uri"], ask["uri"]} == {"u1", "u2"}
    top, ask = choose([a, song("u3", "Space and Time", "Cat", 80)], {}, set(), None, set())  # one clearly more popular
    assert ask is None and top["uri"] == "u3"


def test_plays_are_counted_once_per_song(tmp_path):
    p = Plays(tmp_path / "p.json")
    p.add("u1"); p.add("u1"); p.add("u2"); p.add("u1")
    assert p.count("u1") == 2 and p.count("u2") == 1
    assert Plays(tmp_path / "p.json").count("u1") == 2


# ---- the song that starts late ----
def test_a_song_that_began_under_buddys_voice_is_restarted_but_a_fresh_one_is_not(settings):
    calls = []

    class S(Spotify):
        def __init__(self, progress):
            super().__init__(settings)
            self.progress = progress

        async def _api(self, method, path, **kw):
            return {"progress_ms": self.progress}

        async def _with_device(self, method, path, **kw):
            calls.append((method, path))
    s = S(6000)
    s.start_over_at = time.monotonic()
    asyncio.run(s.rewind_if_late())
    assert calls == [("PUT", "/me/player/seek?position_ms=0")] and s.start_over_at == 0.0
    calls.clear()
    s2 = S(600)
    s2.start_over_at = time.monotonic()
    asyncio.run(s2.rewind_if_late())
    assert calls == []
    s3 = S(9000)  # an old request: left alone
    s3.start_over_at = time.monotonic() - 100
    asyncio.run(s3.rewind_if_late())
    assert calls == []


# ---- what is said ----
def test_likes_queue_history_and_alarm_sounds_are_understood_at_once():
    m = lambda t: intents.match(t, NOW, {})
    for t in ("add this to my likes", "add this to my liked songs", "like this song"):
        assert m(t).args == {"action": "favourite"}
    assert m("play space and time next").args == {"action": "play_next", "query": "space and time"}
    assert m("play this next").args == {"action": "play_next", "query": ""}
    assert m("what did we listen to yesterday").args == {"action": "history", "query": "yesterday"}
    assert m("play me the alarm sounds so I can choose").name == "alarm_sounds"
    assert m("play me all of the alarm sounds").name == "alarm_sounds"
    assert m("play space and time").args["action"] == "play"  # an ordinary request is untouched


def test_an_old_link_says_so_before_trying(settings):
    sp = Spotify(settings)
    sp.state["scope"] = "user-read-playback-state"
    assert not sp.can("user-library-modify")
    sp.state.pop("scope")
    assert sp.can("user-library-modify")  # not known yet: the call itself finds out


def test_time_and_date_answers_are_not_reworded():
    from buddy import reword
    assert "time" not in reword.LIGHT and "date" not in reword.LIGHT and reword.REWORD_BUDGET_S <= 0.5


# ---- music over the mic ----
def test_the_mic_is_cleaned_of_music_before_listening_for_the_wake_word(settings):
    from buddy.echo import EchoReference
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    SR = 16000
    rng = np.random.default_rng(3)
    t = np.arange(SR * 6) / SR
    music = (0.3 * np.sin(2 * np.pi * 220 * t) + 0.2 * np.sin(2 * np.pi * 440 * t) + 0.1 * rng.standard_normal(len(t)))
    ref = EchoReference()
    ref.add((music * 20000).astype("<i2").tobytes(), SR, now=time.monotonic() - 6)
    s.echo = ref
    lag = int(0.3 * SR)
    mic = np.zeros_like(music)
    mic[lag:] = 0.8 * music[:-lag]
    mic16 = (mic * 20000).astype(np.int16)
    out = []
    for i in range(0, len(mic16), 1920):
        out.append(asyncio.run(s._without_music(mic16[i:i + 1920])))
    tail_in, tail_out = mic16[-1920 * 8:].astype(float), np.concatenate(out)[-1920 * 8:].astype(float)
    assert np.mean(tail_out ** 2) < 0.3 * np.mean(tail_in ** 2)  # at least 5 dB of music gone
    s.echo = None
    assert np.array_equal(asyncio.run(s._without_music(mic16[:1920])), mic16[:1920])  # nothing known: untouched


# ---- alarm sounds and timers ----
def test_an_alarm_waits_for_buddy_to_finish_a_sentence(settings):
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    s.state = "speaking"
    s.call = None
    hub.ALARM_WAIT_S = 3.0

    async def go():
        async def finish():
            await asyncio.sleep(0.5)
            s.state = "idle"
        asyncio.create_task(finish())
        t0 = time.monotonic()
        await hub._let_speech_finish(s)
        return time.monotonic() - t0
    waited = asyncio.run(go())
    assert 0.4 < waited < 1.5
    s.state = "speaking"
    hub.ALARM_WAIT_S = 0.6  # never waits for ever
    assert asyncio.run(hub._let_speech_finish(s)) is None


def test_the_firmware_holds_a_timer_while_buddy_is_mid_sentence():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "firmware" / "buddy" / "buddy_main.cpp").read_text()
    assert "waits for the end of it, up to 45 s" in src and "spkRate == SAMPLE_RATE && speakLevel" in src
