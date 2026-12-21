"""Plan S, phase 1a: duck, don't pause.

Before: whenever Buddy spoke over Spotify, Buddy paused the Spotify app through its Web API and started it again
afterwards. That pause-and-resume cycle was behind the whole family of "off came back on" bugs (20 Dec 2026), and each
call could be refused ("Restriction violated") or arrive late.
Now Spotify keeps playing in its app. While Buddy listens the music slides down to 15% (in 150 ms; Phase 2a made it 10%) and back up
(in 400 ms); while Buddy speaks the board plays Buddy's voice (it can only play one sound at a time), so the music
simply isn't sent for those moments and fades back in afterwards. Spotify is only really paused for "pause", "stop"
and "off" - and then it stays paused.
"""
import asyncio
import time

import numpy as np

from buddy import spotify_speaker
from buddy.spotify_speaker import DOWN_S, DUCK_TO, UP_S, Ducker, Resampler
from tests.test_music import Board, player
from tests.test_spotify_speaker import Controls, sound

run = asyncio.run


class LevelBoard(Board):
    """A desk unit that keeps the sound it was sent, so a test can measure how loud the music got."""

    def __init__(self):
        super().__init__()
        self.pcm = bytearray()

    async def send_audio(self, seq, pcm):
        await super().send_audio(seq, pcm)
        self.pcm += pcm

    def windows(self) -> list[float]:
        """How loud (RMS, 0-1) each 50 ms of the sound sent since the last call was."""
        x = np.frombuffer(bytes(self.pcm), "<i2").astype(float) / 32000 if self.pcm else np.zeros(0)
        self.pcm.clear()
        n = 1600  # 50 ms at 32 kHz
        return [float(np.sqrt(np.mean(x[i:i + n] ** 2))) for i in range(0, len(x) - n + 1, n)]


def rising(xs):
    return all(b >= a * 0.97 for a, b in zip(xs, xs[1:]))


def falling(xs):
    return all(b <= a * 1.03 for a, b in zip(xs, xs[1:]))


async def feed(r, n, pause=0.02):
    for _ in range(n):
        r.feed_data(sound())
        await asyncio.sleep(pause)


async def start(settings, board=None):
    board = board or LevelBoard()
    p = player(settings, board)
    sp = p.spotify
    sp.control = ctl = Controls()
    r = asyncio.StreamReader()
    sp.connected = True
    sp.stopped_at = -1e9
    task = asyncio.create_task(sp._pump(r))
    await feed(r, 14)  # past the first 0.4 s that's collected before a stream starts
    board.windows()
    return board, p, sp, ctl, r, task


async def finish(r, task):
    r.feed_eof()
    await task


# ---------- the gain, on its own ----------
def test_the_duck_goes_down_in_150_ms_and_up_in_400_ms():
    d = Ducker(1.0)
    start_, end = d.advance(DUCK_TO, DOWN_S)
    assert (start_, round(end, 3)) == (1.0, DUCK_TO)  # all the way down in the time asked for
    start_, end = d.advance(DUCK_TO, 1.0)
    assert end == DUCK_TO  # and it stays there
    d.advance(1.0, UP_S)
    assert abs(d.level - 1.0) < 1e-6  # all the way back up in the time asked for
    half = Ducker(1.0)
    assert 0.5 < half.advance(DUCK_TO, DOWN_S / 2)[1] < 0.7  # a straight slide, not a jump


def test_after_buddys_voice_the_music_comes_in_from_silence():
    d = Ducker(0.0)
    assert d.advance(1.0, 0.05)[1] < 0.2  # the first 50 ms are barely there
    d.advance(1.0, 0.5)
    assert d.level == 1.0


def test_the_resampler_slides_the_gain_across_a_piece_of_sound():
    rs = Resampler(48000, 32000, 1)
    mono = np.ones(2400, np.float32) * 0.5
    flat = np.frombuffer(rs.process(mono, 1.0), "<i2")
    rs2 = Resampler(48000, 32000, 1)
    ramped = np.frombuffer(rs2.process(mono, (0.0, 1.0)), "<i2")
    assert abs(int(ramped[5])) < abs(int(flat[5])) * 0.1  # starts silent
    assert abs(int(ramped[-1]) - int(flat[-1])) < 400  # ends at full


# ---------- the whole pump ----------
def test_a_talk_turn_never_pauses_or_resumes_spotify(settings):
    async def go():
        board, p, sp, ctl, r, task = await start(settings)
        assert sp.playing and p.active
        board.state = "speaking"  # Buddy answers something
        got = board.got
        await feed(r, 20)
        assert board.got == got  # nothing talks over Buddy's voice
        assert p.active and sp.active  # Spotify is still on, underneath
        board.state = "idle"
        await feed(r, 14)
        assert board.got > got  # and it's heard again
        assert ctl.calls == []  # not one pause, not one resume
        await finish(r, task)
    run(go())


def test_listening_ducks_the_music_to_15_percent_and_it_comes_back(settings):
    async def go():
        board, p, sp, ctl, r, task = await start(settings)
        await feed(r, 6)
        full = np.median(board.windows())
        assert full > 0.05
        board.state = "listening"  # "hey buddy..."
        await feed(r, 10)
        down = board.windows()
        assert down[0] / full > 0.3  # the first 50 ms are on the way down: a slide, not a click
        assert falling(down)
        assert abs(down[-1] / full - DUCK_TO) < 0.03  # and it settles at 15%
        assert down[3] / full < DUCK_TO * 1.2  # within about 150 ms
        board.state = "idle"
        await feed(r, 14)
        up = board.windows()
        assert rising(up)  # a smooth rise
        assert up[3] / full < 0.9 and up[-1] / full > 0.95  # about 400 ms to be back
        assert ctl.calls == []
        await finish(r, task)
    run(go())


def test_music_fades_in_from_silence_after_buddy_has_spoken(settings):
    async def go():
        board, p, sp, ctl, r, task = await start(settings)
        await feed(r, 4)
        full = np.median(board.windows())
        board.state = "speaking"
        await feed(r, 6)
        board.windows()
        board.state = "idle"
        await feed(r, 20)
        heard = board.windows()
        assert heard[0] / full < 0.2 and heard[-1] / full > 0.95  # never a click: always a fade
        assert rising(heard)
        await finish(r, task)
    run(go())


def test_an_alarm_or_a_call_doesnt_pause_spotify_either(settings):
    async def go():
        board, p, sp, ctl, r, task = await start(settings)
        board.ringing = True  # an alarm
        await feed(r, 10)
        board.ringing = None
        await feed(r, 14)
        assert ctl.calls == [] and p.active
        await finish(r, task)
    run(go())


# ---------- off means off ----------
def test_off_pauses_once_and_it_stays_off_whatever_buddy_is_doing(settings):
    async def go():
        board, p, sp, ctl, r, task = await start(settings)
        board.state = "listening"  # "hey buddy, off"
        p.pause()
        assert not p.active  # off, at once: not "still on for another couple of seconds"
        for state in ("listening", "thinking", "speaking", "idle"):  # the song's tail keeps arriving the whole time
            board.state = state
            await feed(r, 6)
        assert ctl.calls == ["pause"]  # paused once; never started again
        assert not p.active
        await finish(r, task)
    run(go())


def test_the_tail_of_the_song_after_off_isnt_music_to_wait_for(settings):
    async def go():
        board, p, sp, ctl, r, task = await start(settings)
        p.pause()
        board.windows()
        before = board.got
        await feed(r, 8)
        assert board.got == before  # nothing more is sent to the radio
        assert not sp.active and not sp.playing
        await finish(r, task)
    run(go())


def test_asking_for_music_again_after_off_plays_it(settings):
    async def go():
        board, p, sp, ctl, r, task = await start(settings)
        p.pause()
        sp.note_start()  # "play some music": an explicit start clears the hold at once
        await feed(r, 16)
        assert sp.active and sp.playing
        await finish(r, task)
    run(go())


def test_ducking_constants_match_the_plan():
    assert spotify_speaker.DUCK_TO == 0.10 and spotify_speaker.DOWN_S == 0.15 and spotify_speaker.UP_S == 0.4
    from buddy import music
    assert music.DUCK == spotify_speaker.DUCK_TO  # the music folder dips to the same level
