"""Plan S, phase 2a: duck hard on wake.

Over music a clear "hey buddy" used to dim the music only once the board's light had gone to "listening" (a moment
later, after the wake sound was queued), so the first words of the sentence were still under the song.
Now the music is at 10% the instant the wake word is decided, and comes back once the turn is over.
"""
import asyncio
import time
from types import SimpleNamespace

import numpy as np

from buddy import music, spotify_speaker
from buddy.music import DUCK, WAKE_HOLD_S, _level
from tests.test_plan_s_phase1a import falling, feed, rising, start
from tests.test_quiet_wake import setup

run = asyncio.run


class Fake:
    def __init__(self, state="idle", quietly=False, duck_until=0.0):
        self.state, self.quietly, self.duck_until = state, quietly, duck_until


def test_the_wake_duck_is_ten_percent_everywhere():
    assert DUCK == 0.10 and spotify_speaker.DUCK_TO == DUCK


def test_listening_ducks_but_a_quiet_check_does_not():
    assert _level([Fake("listening")]) == DUCK and _level([Fake("thinking")]) == DUCK
    assert _level([Fake("listening", quietly=True)]) == 1.0 and _level([Fake("idle")]) == 1.0


def test_a_wake_ducks_before_the_board_even_says_listening():
    s = Fake("idle", duck_until=time.monotonic() + 1.0)
    assert _level([s]) == DUCK
    s.duck_until = time.monotonic() - 0.01
    assert _level([s]) == 1.0  # and it lets go by itself if nothing follows


def test_a_clear_hey_buddy_over_music_ducks_at_once(settings):
    hub, s, ws, spoken = setup(settings, "")
    hub.music = SimpleNamespace(active=True)
    seen = []

    async def go():
        real = s.earcon

        async def earcon(name, *a, **k):
            seen.append(_level([s]))  # what the music was doing as the wake sound went out
            await real(name, *a, **k)
        s.earcon = earcon
        s._quiet_before = lambda: False
        await s._on_audio(np.zeros(512, np.int16), SimpleNamespace(confident=True, score=0.95), [0.0])
        await asyncio.sleep(0.05)
    run(go())
    assert seen and seen[0] == DUCK
    assert _level([s]) == DUCK  # and it stays ducked while it listens


def test_the_music_reaches_ten_percent_and_comes_back_after(settings):
    async def go():
        board, p, sp, ctl, r, task = await start(settings)
        await feed(r, 6)
        loud = board.windows()
        board.state = "listening"
        await feed(r, 12)
        down = board.windows()
        board.state = "idle"
        await feed(r, 24)
        up = board.windows()
        r.feed_eof()
        await task
        return loud, down, up
    loud, down, up = run(go())
    full = max(loud) if loud else 1
    assert down and min(down) <= 0.12 * full  # right down at about a tenth
    assert falling(down[:4]) and rising(up) and up[-1] > 0.8 * full
