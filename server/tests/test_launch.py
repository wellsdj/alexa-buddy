"""2.2: the Buddy 2 opening plays when asked ("introduce v2"), and never by itself (not when the desk unit is plugged in).
The recording itself is the user's file in data/launch/ (never in the repo): no file, Buddy says so."""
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


import pytest

from datetime import datetime
from zoneinfo import ZoneInfo

from buddy import intents
from buddy.brain import Conversation
from tests.test_claude import make_brain


NOW = datetime(2026, 12, 19, 10, 0, tzinfo=ZoneInfo("Europe/London"))


def test_there_is_nothing_to_play_without_the_recording(tmp_path):
    l = Launch(tmp_path)
    assert not l.ready() and l.status() == {"ready": False, "times_played": 0}


def test_each_play_is_counted_and_remembered(tmp_path):
    l = Launch(tmp_path)
    l.path.parent.mkdir(parents=True)
    l.path.write_bytes(b"x")
    assert l.ready()
    l.mark_played()
    l.mark_played()
    assert Launch(tmp_path).status() == {"ready": True, "times_played": 2}


def test_a_sound_file_becomes_the_boards_own_sound(tmp_path):
    f = tmp_path / "a.mp3"
    tone(f, seconds=1.0)

    async def go():
        return b"".join([c async for c in file_pcm(str(f))])
    pcm = asyncio.run(go())
    assert 0.8 * BYTES_PER_S < len(pcm) < 1.3 * BYTES_PER_S  # about a second of 16 kHz mono


@pytest.mark.parametrize("said", ["introduce v2", "Introduce V2.", "introduce version two", "introduce version 2", "introduce buddy 2",
                                  "introduce buddy two", "please introduce v two", "can you introduce version two please",
                                  "play the version two opening", "play the buddy 2 intro", "launch buddy 2", "introduce v to",
                                  # the ways the speech-to-text wrote it that were missed before (Dec 2026)
                                  "Introduce V2, please.", "Introduce V-2.", "Introduce v.2", "Introduce B2.", "Introduced V2.",
                                  "Introduce V2 now.", "Introduce V2 again.", "Do the V2 intro.", "Introduce Buddy 2.0",
                                  "Introduce version 2.0", "Introduce the new version.", "Do your intro."])
def test_introduce_v2_is_understood(said):
    assert (intents.match(said, NOW) or intents.Intent("none")).name == "introduce_v2"


@pytest.mark.parametrize("said", ["introduce yourself", "introduce me to your friend", "what version are you on", "play some music",
                                  "introduce v2 to my dad's laptop and then email it",
                                  "introduce my friend to you", "do my homework", "what's new in version two"])
def test_other_things_are_not_the_opening(said):
    assert (intents.match(said, NOW) or intents.Intent("none")).name != "introduce_v2"


def test_asking_plays_the_opening_in_full_and_you_can_ask_again(settings):
    hub, s, board = scene(settings)
    put_recording(settings)
    hub.awake = True

    async def ask():
        await hub.respond(s, "introduce v2")
        for _ in range(100):
            await asyncio.sleep(0.1)
            if hub.launch.status()["times_played"] and not hub._launching:
                break
    asyncio.run(ask())
    assert heard(board) == [(launch.TEXT, True)] and board.audio > 0
    assert hub.launch.status()["times_played"] == 1
    assert hub._morning_state()["version_said"]  # it has been said: the evening rundown won't repeat the update
    asyncio.run(ask())  # asking again plays it again: it's on request, not once-only
    assert hub.launch.status()["times_played"] == 2


def test_without_the_recording_buddy_says_so_instead(settings):
    hub, s, board = scene(settings)
    hub.awake = True
    asyncio.run(hub.respond(s, "introduce v2"))
    said = [m for m in board.msgs if m["type"] == "audio_start"]
    assert said and "opening recording" in said[0]["text"] and not hub.launch.status()["times_played"]


def test_plugging_in_the_desk_unit_never_plays_it(settings):
    hub, s, board = scene(settings)
    put_recording(settings)
    hub.awake = True

    async def go(uptime):
        s.info = {"uptime": uptime}
        await hub.greet(s)
        await asyncio.sleep(0.3)
    asyncio.run(go(5))          # just plugged in, the recording is there
    assert not heard(board) and hub.launch.status()["times_played"] == 0


def test_the_opening_is_not_cut_into_by_the_sound_of_itself(settings):
    """The recording is loud and has a voice in it, and the mic hears it back: that must not count as someone talking over it."""
    import numpy as np
    hub, s, board = scene(settings)
    s.playing_file = True
    loud = (np.random.default_rng(1).standard_normal(1920) * 8000).astype(np.int16)
    s.barge_voiced = 0.0
    s._barge_listen(loud, [0.9] * 4)
    assert s.barge_voiced == 0.0 and not s.barge_checking


# ---- 21 Dec 2026: "Introduce V2." and "Introduced version 2." said to the real, streaming Buddy played nothing ----
def _streaming_scene(settings, lines):
    from tests.test_streaming import streamed_hub, StreamingClaude
    hub, s, board, apis = streamed_hub(settings, StreamingClaude())
    settings.update({"fact_check": False, "morning_briefing": False})
    assert settings["speak_mode"] == "stream"  # the way Buddy really runs
    apis.transcripts = list(lines)
    put_recording(settings)
    hub.awake = True
    return hub, s, board


@pytest.mark.parametrize("line", ["Introduce V2.", "Introduced version 2."])
def test_the_opening_plays_when_buddy_is_streaming_replies_like_it_really_does(settings, line):
    import numpy as np
    hub, s, board = _streaming_scene(settings, [line])
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5))
    assert hub.launch.status()["times_played"] == 1
    assert (launch.TEXT, True) in heard(board) and board.audio > 0
    assert any(e["event"] == "opening" and e["played"] for e in hub.log)


def test_streamed_answers_are_in_the_black_box_too(settings):
    import numpy as np
    hub, s, board = _streaming_scene(settings, ["introduce v2"])
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5))
    rows = hub.turns.recent(5)
    assert rows and rows[-1]["heard"] == "introduce v2" and rows[-1]["route"] == "introduce_v2"


def test_buddy_knows_it_can_introduce_v2(settings):
    from buddy import selfknow
    from tests.test_launch import scene
    hub, s, board = scene(settings)
    sheet = selfknow.fact_sheet(hub.brain, hub.conv, "modes")
    assert "introduce v2" in sheet and "never say you don't" in sheet
