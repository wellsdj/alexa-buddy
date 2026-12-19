"""2.1: the Buddy 2 opening plays once, the first time the desk unit is switched on after the update, then never again.
The recording itself is the user's file in data/launch/ (never in the repo): no file, nothing plays."""
import asyncio
import math
import wave

from buddy import launch
from buddy.launch import Launch
from buddy.mouth import BYTES_PER_S, file_pcm
from tests.test_floor import heard, scene


def tone(path, seconds=1.0, rate=44100):
    """A little stereo tone, standing in for the real recording."""
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        n = int(seconds * rate)
        w.writeframes(b"".join(int(8000 * math.sin(i / 20)).to_bytes(2, "little", signed=True) * 2 for i in range(n)))


def put_recording(settings):
    f = Launch(settings.data_dir).path
    f.parent.mkdir(parents=True, exist_ok=True)
    tone(f)
    return f


def test_nothing_plays_without_the_recording(tmp_path):
    assert not Launch(tmp_path).pending()


def test_it_is_pending_until_played_and_then_never_again(tmp_path):
    l = Launch(tmp_path)
    l.path.parent.mkdir(parents=True)
    l.path.write_bytes(b"x")
    assert l.pending() and not l.played()
    l.mark_played()
    assert l.played() and not l.pending()
    assert not Launch(tmp_path).pending()  # still remembered after a restart


def test_a_sound_file_becomes_the_boards_own_sound(tmp_path):
    f = tmp_path / "a.mp3"
    tone(f, seconds=1.0)

    async def go():
        return b"".join([c async for c in file_pcm(str(f))])
    pcm = asyncio.run(go())
    assert 0.8 * BYTES_PER_S < len(pcm) < 1.3 * BYTES_PER_S  # about a second of 16 kHz mono


def test_the_opening_is_played_once_in_full_and_then_remembered(settings):
    hub, s, board = scene(settings)
    put_recording(settings)
    hub.awake = True
    assert asyncio.run(hub.play_launch(s)) is True
    assert heard(board) == [(launch.TEXT, True)]
    assert board.audio > 0 and hub.launch.played()
    again = len(board.msgs)
    assert asyncio.run(hub.play_launch(s)) is False  # never again
    assert len(board.msgs) == again
    assert hub._morning_state()["version_said"]  # the update has been said: the evening rundown won't repeat it


def test_it_is_not_marked_as_played_if_it_never_got_said(settings):
    hub, s, board = scene(settings)
    put_recording(settings)
    hub.awake = False  # told "off": awake_only lines wait, and give up
    async def go():
        return await hub.announce(s, launch.TEXT, audio=str(hub.launch.path), awake_only=True, give_up_s=0.3)
    assert asyncio.run(go()) is False
    assert not hub.launch.played() and hub.launch.pending()  # it'll play next time


def test_switching_on_starts_it_but_a_wifi_reconnect_does_not(settings):
    hub, s, board = scene(settings)
    put_recording(settings)
    started = []

    async def fake(sess):
        started.append(1)
    hub.play_launch = fake

    async def go(uptime):
        s.info = {"uptime": uptime}
        await hub.greet(s)
        await asyncio.sleep(0.05)
    asyncio.run(go(900))       # been on for 15 minutes: just a reconnect
    assert not started
    asyncio.run(go(5))         # just plugged in
    assert started == [1]


def test_status_says_whether_the_opening_is_ready(settings):
    hub, s, board = scene(settings)
    assert hub.launch.status() == {"ready": False, "played": False}
    put_recording(settings)
    assert hub.launch.status() == {"ready": True, "played": False}
