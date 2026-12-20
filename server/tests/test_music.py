"""Dec 2026: Buddy plays a folder of tracks on the Mac, and can fill it with free, legal ones (Spotify: test_spotify_speaker)."""
import asyncio
from datetime import datetime
import json
import time
import wave
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from buddy import intents, music
from buddy.brain import Conversation, quick_failed
from buddy.free_music import FreeMusic, pick, safe, seconds
from buddy.music import Library, MusicPlayer, Track, from_name
from tests.test_llm_brain import make_brain, run


def tone(path, seconds=1.0, hz=440, rate=44100):
    path.parent.mkdir(parents=True, exist_ok=True)
    x = (np.sin(2 * np.pi * hz * np.arange(int(rate * seconds)) / rate) * 8000).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.repeat(x, 2).tobytes())


class Board:
    role, id, state, ringing = "device", "d1", "idle", None

    def __init__(self):
        self.seq, self.info, self.sent, self.got = 0, {"fw": "1.8.9"}, [], 0

    async def send_json(self, m):
        self.sent.append(m)

    async def send_audio(self, seq, pcm):
        assert seq == self.seq and len(pcm) <= 3200 and len(pcm) % 2 == 0
        self.got += len(pcm)


def player(settings, *boards):
    hub = SimpleNamespace(sessions={b.id: b for b in boards}, calls=SimpleNamespace(current=None))
    return MusicPlayer(settings, hub)


def lib(*tracks):
    out = Library.__new__(Library)
    out.tracks = [Track(str(i), *t) if isinstance(t, tuple) else t for i, t in enumerate(tracks)]
    return out


def test_names_tags_folders_and_playlist_files(settings, tmp_path):
    assert from_name(tmp_path / "03 - Daft Punk - One More Time.mp3") == ("One More Time", "Daft Punk")
    assert from_name(tmp_path / "99 Problems.mp3")[0] in ("99 Problems", "Problems")
    library = Library(settings)
    f = library.folder
    tone(f / "gym" / "Daft Punk - One More Time.wav")
    tone(f / "Blur - Song 2.wav")
    (f / "broken.mp3").write_bytes(b"not music")
    (f / "notes.txt").write_text("hi")
    (f / "Party.m3u").write_text("#EXTM3U\n#EXTINF:200,Daft Punk - One More Time\nC:\\music\\Blur - Song 2.mp3\n")
    assert library.scan() == 2
    assert library.playlists() == {"gym": 1, "Party": 2}
    assert [p.rsplit("/")[-1] for p in library.bad] == ["broken.mp3"]
    # the second look opens nothing again, even after a restart
    again = Library(settings)
    real, music.read_tags = music.read_tags, None
    try:
        assert library.scan() == 2
        (f / "broken.mp3").unlink()
        assert again.scan() == 2
    finally:
        music.read_tags = real


@pytest.mark.parametrize("query, what, name", [
    ("one more time", "track", "One More Time"),
    ("some daft punk", "artist", "Daft Punk"),
    ("one more time by daft punk", "track", "One More Time"),
    ("my gym playlist", "playlist", "gym"),
    ("daft bunk", "artist", "Daft Punk"),  # misheard
    ("parklife blur", "track", "Parklife"),
    ("discovery", "album", "Discovery"),
])
def test_finding_what_was_asked_for(query, what, name):
    l = lib(Track("a", "One More Time", "Daft Punk", "Discovery", "House", ["gym"]), ("Parklife", "Blur"))
    assert l.find(query)[:2] == (what, name)
    assert l.find("stairway to heaven") is None


def test_plays_through_the_board_waits_while_buddy_talks_and_moves_on(settings, monkeypatch):
    monkeypatch.setattr(music, "SETTLE_S", 0.05)

    async def go():
        board = Board()
        p = player(settings, board)
        tone(p.library.folder / "A - First.wav", 2.0)  # longer than the board's head start
        tone(p.library.folder / "B - Second.wav", 2.0, 300)
        assert await p.play("first") == "Playing First by A."
        pump = asyncio.create_task(p._pump())
        await asyncio.sleep(0.5)
        assert p.playing and p.now.title == "First" and board.got > 10000
        assert board.sent[0]["type"] == "audio_start" and board.sent[0]["rate"] == 32000 and board.sent[0]["music"]
        assert p.now_playing() == "This is First by A."
        board.state = "speaking"  # Buddy's own voice takes the speaker
        await asyncio.sleep(0.3)
        got, at = board.got, p.pos
        assert not p.playing and p.active and board.sent[-1]["type"] == "audio_end"
        assert at < got / 64000  # goes back to what was really heard, not what was sent ahead
        await asyncio.sleep(0.3)
        assert board.got == got
        board.state = "idle"
        for _ in range(60):
            await asyncio.sleep(0.1)
            if not p.active:
                break
        assert not p.active and p.error == ""  # both played to the end, then stopped
        assert board.got >= 2 * 1.1 * 64000
        assert p.skip() == "Nothing's playing right now."
        pump.cancel()
    asyncio.run(go())


def test_quiet_and_loud_files_decode_to_the_boards_format(settings, tmp_path):
    tone(tmp_path / "x.wav", 2.0)
    d = music.Decoder(str(tmp_path / "x.wav"), 32000)
    n = 0
    while b := d.read():
        n += len(b)
    assert abs(n - 2.0 * 64000) < 4000
    d = music.Decoder(str(tmp_path / "x.wav"), 32000, start_s=1.5)
    n = 0
    while b := d.read():
        n += len(b)
    assert n < 1.0 * 64000


def test_pause_volume_a_bad_file_and_an_empty_folder(settings, monkeypatch):
    monkeypatch.setattr(music, "SETTLE_S", 0.0)

    async def go():
        board = Board()
        p = player(settings, board)
        said = await p.play("anything")
        assert "empty" in said and not quick_failed(said)
        assert p.set_volume(150) == "Music at 100 percent." and settings["music_volume"] == 100
        tone(p.library.folder / "Good.wav", 5)
        await p.scan()
        p._set([Track("/nowhere.mp3", "Gone"), p.library.tracks[0]])
        pump = asyncio.create_task(p._pump())
        await asyncio.sleep(0.8)
        assert p.now.title == "Good" and p.playing and "Gone" in p.error
        p.pause()
        await asyncio.sleep(0.2)
        got = board.got
        await asyncio.sleep(0.2)
        assert board.got == got and not p.active
        assert await p.play() == "" and p.active and p.pos > 0  # "play": carries on where it was
        pump.cancel()
    asyncio.run(go())


# ---------- Spotify is back (Dec 2026), through Buddy's own speaker ----------
def test_music_comes_from_spotify_and_the_folder_when_asked(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    played = []

    class Ctl:
        connected = True

        async def play(self, query="", kind=""):
            played.append(("spotify", query))
            return f"Playing {query or 'it'} on Spotify."

        async def playlist_names(self):
            return "Your Spotify playlists are Jazz and Gym."

    class FakePlayer:
        active, folder_active, paused = True, False, False
        spotify = SimpleNamespace(binary="/x/librespot", signed_in=True, active=False, name="Buddy", control=Ctl())

        async def play(self, query="", kind="", shuffle=False):
            played.append(query)
            return f"Playing {query}."

        def pause(self):
            played.append("paused")
            return ""
    brain.music = FakePlayer()
    assert run(brain.handle("play parklife on spotify", Conversation())).text == "Playing parklife on Spotify."
    assert played == [("spotify", "parklife")]
    assert run(brain.handle("play parklife", Conversation())).text == "Playing parklife on Spotify."  # the default
    assert run(brain.handle("play parklife from my music folder", Conversation())).text == "Playing parklife."
    settings.update({"music_source": "folder"})  # "use my music folder by default"
    assert run(brain.handle("play parklife", Conversation())).text == "Playing parklife."
    settings.update({"music_source": "spotify"})
    run(brain.handle("stop", Conversation()))
    assert played[-1] == "paused"
    brain.music.spotify.control = SimpleNamespace(connected=False)  # speaker only: say how to use it
    said = run(brain.handle("play my jazz playlist on spotify", Conversation())).text
    assert "pick Buddy" in said and "Spotify" in said
    from tests.fakes import claude_message, claude_text
    claude.script = [claude_message(claude_text("Sure."))]
    run(brain.handle("can you connect to my spotify account please mate", Conversation()))
    req = claude.requests[-1]
    system = " ".join(" ".join(b["text"] for b in req["system"]).split())
    assert "Music comes from their Spotify" in system and "folder = true" in system
    tool = next(t for t in req["tools"] if t["name"] == "music")
    assert "from Spotify" in tool["description"] and "folder" in tool["input_schema"]["properties"]


def test_music_words():
    from datetime import datetime
    assert intents.match("play some lofi", datetime.now()).args == {"action": "play", "query": "some lofi"}
    assert intents.match("stop the music", datetime.now()).args == {"action": "pause"}


def test_a_playlist_plays_in_order_and_shuffles_when_asked(settings):
    """Dec 2026: playlists were always shuffled, whatever order the songs were meant to be in."""
    async def go():
        p = player(settings, Board())
        names = ["Afterglow", "Through The Night", "Ascend", "How I Feel", "Sleepless"]
        for n, name in zip((1, 2, 3, 5, 10), names):  # (10 comes after 2, and a missing number is fine)
            tone(p.library.folder / "Afterglow" / f"{n} - Lynnic - {name}.wav", 0.1)
        titles = lambda: [t.title for t in p.queue]  # noqa: E731
        assert await p.play("my afterglow playlist") == "Playing Afterglow." and titles() == names
        assert p.skip() == "" and p.now.title == "Through The Night"
        assert p.skip(back=True) == "" and p.now.title == "Afterglow"
        p.skip()
        music.random.seed(3)
        assert await p.shuffle() == "Shuffled."
        assert p.now.title == "Through The Night" and titles() != names and sorted(titles()) == sorted(names)
        assert await p.shuffle(False) == "Back in order."
        assert p.now.title == "Through The Night" and titles() == names
        p.skip()
        assert p.now.title == "Ascend"
        music.random.seed(3)
        assert await p.play("afterglow", shuffle=True) == "Shuffling Afterglow." and titles() != names
        assert (await p.play("afterglow", "track")).startswith("Playing Afterglow by") and p.now.title == "Afterglow"
        (p.library.folder / "Mine.m3u").write_text("10 - Lynnic - Sleepless.wav\n3 - Lynnic - Ascend.wav\n")
        await p.scan()
        await p.play("mine")
        assert titles() == ["Sleepless", "Ascend"]
    asyncio.run(go())


@pytest.mark.parametrize("said, args", [
    ("shuffle my afterglow playlist", {"action": "play", "query": "my afterglow playlist", "shuffle": True}),
    ("play afterglow on shuffle", {"action": "play", "query": "afterglow", "shuffle": True}),
    ("shuffle the music", {"action": "shuffle"}), ("turn on shuffle", {"action": "shuffle"}),
    ("shuffle", {"action": "shuffle"}), ("turn shuffle off", {"action": "unshuffle"}),
    ("play it in order", {"action": "unshuffle"}),
    ("play the song afterglow", {"action": "play", "query": "afterglow", "kind": "track"}),
    ("play my afterglow playlist", {"action": "play", "query": "my afterglow playlist"}),
    ("skip", {"action": "next"}), ("next song", {"action": "next"}),
])
def test_shuffle_words(said, args):
    from datetime import datetime
    hit = intents.match(said, datetime.now())
    assert (hit.args if hit and hit.name == "music" else None) == args


# ---------- free tracks ----------
ALBUM = {"metadata": {"licenseurl": "http://creativecommons.org/licenses/by/3.0/", "creator": "The Band"}, "files": [
    {"name": "01.mp3", "title": "One", "format": "VBR MP3", "length": "03:05", "size": "1000", "creator": "Solo"},
    {"name": "01_64kb.mp3", "title": "One", "format": "64Kbps MP3", "length": "03:05", "size": "500"},
    {"name": "02.mp3", "title": "../../Two", "format": "VBR MP3", "length": "200.5", "size": "1000"},
    {"name": "mix.mp3", "title": "Mix", "format": "VBR MP3", "length": "59:00", "size": "1000"},
    {"name": "01.flac", "title": "One", "format": "Flac", "length": "185", "size": "1000"}]}


def test_only_proper_songs_that_are_free_to_share():
    assert seconds("08:05") == 485 and seconds("1:00:00") == 3600 and seconds("x") == 0
    assert [(t["artist"], t["title"]) for t in pick(ALBUM)] == [("Solo", "One"), ("The Band", "Two")]
    assert pick({**ALBUM, "metadata": {"licenseurl": "http://example.com"}}) == []
    assert "/" not in safe("../../etc/passwd") and not safe("../x").startswith(".")


def test_downloads_into_a_playlist_with_the_credits(settings, monkeypatch):
    asked = []

    def server(req):
        asked.append(str(req.url))
        assert req.url.host == "archive.org"
        if "advancedsearch" in req.url.path:
            return httpx.Response(200, json={"response": {"docs": [{"identifier": "gone"}, {"identifier": "alb"}]}})
        if req.url.path == "/metadata/gone":
            return httpx.Response(500)
        if req.url.path == "/metadata/alb":
            return httpx.Response(200, text=json.dumps(ALBUM))
        return httpx.Response(200, content=b"sound") if "01" in req.url.path else httpx.Response(404)

    async def go():
        library = Library(settings)
        monkeypatch.setattr(library, "scan", lambda: 1)
        free = FreeMusic(library, httpx.AsyncClient(transport=httpx.MockTransport(server)))
        assert "What style" in free.start("some free music")
        assert "downloading 5 free lofi tracks" in free.start("some lofi", 5)
        assert "still downloading" in free.start("jazz")
        await free.task
        assert free.got == 1 and not free.busy
        assert sorted(p.name for p in (library.folder / "Lofi").iterdir()) == [
            "Solo - One.mp3", "Where these came from.txt"]  # no half-finished files
        assert "by/3.0" in (library.folder / "Lofi" / "Where these came from.txt").read_text()
        # nearly full: stop rather than fill the Mac
        monkeypatch.setattr("buddy.free_music.KEEP_FREE", 10 ** 18)
        free.start("jazz", 5)
        await free.task
        assert free.got == 0 and "nearly full" in free.error
    asyncio.run(go())


@pytest.mark.parametrize("name, codec", [("a.webm", "libopus"), ("b.mp4", "aac")])
def test_web_video_files_are_tracks_too(settings, tmp_path, name, codec):
    """Dec 2026: downloads often come as .webm or .mp4, which were skipped."""
    import av
    from buddy.music import Decoder, Library
    folder = tmp_path / "Buddy Music"
    folder.mkdir(exist_ok=True)
    with av.open(str(folder / name), "w") as out:
        stream = out.add_stream(codec, rate=48000)
        stream.layout = "mono"
        frame = av.AudioFrame.from_ndarray(np.zeros((1, 48000), np.int16), format="s16", layout="mono")
        frame.sample_rate, frame.pts = 48000, 0
        for f in (frame, None):
            for packet in stream.encode(f):
                out.mux(packet)
    lib = Library(settings)
    assert lib.scan() == 1
    assert Decoder(str(folder / name), 32000).read()


def test_music_carries_on_through_a_quiet_check(settings, monkeypatch):
    """The desk unit half-heard "hey buddy" in the song every few seconds, and the music stopped each time."""
    monkeypatch.setattr(music, "SETTLE_S", 0.05)

    async def go():
        board = Board()
        p = player(settings, board)
        tone(p.library.folder / "A - Long.wav", 6)
        await p.play("long")
        pump = asyncio.create_task(p._pump())
        await asyncio.sleep(0.4)
        board.state, board.quietly = "listening", True
        got = board.got
        await asyncio.sleep(0.6)
        assert p.playing and board.got > got and [m["type"] for m in board.sent] == ["audio_start"]
        board.quietly, board.state = False, "speaking"  # it was for Buddy, and Buddy answers
        await asyncio.sleep(0.3)
        assert not p.playing
        pump.cancel()
    asyncio.run(go())


def test_skip_back_loop_and_moving_within_a_song(settings):
    async def go():
        p = player(settings, Board())
        for name in ("A - One", "B - Two", "C - Three"):
            tone(p.library.folder / "Mine" / f"{name}.wav", 0.2)
        await p.play("mine")
        assert p.seek(120) == "" and p.pos == 120
        p.seek(-30)
        assert p.pos == 90
        p.seek(0, absolute=True)
        assert p.pos == 0
        p.skip(count=2)
        assert p.now.title == "Three"
        p.skip(back=True, count=5)
        assert p.now.title == "One"
        assert p.repeat("song") == "Looping this song."
        p._finished()
        assert p.now.title == "One" and not p.paused
        p.skip()
        assert p.now.title == "Two" and p.loop == ""
        p.repeat("all")
        p.skip(count=2)
        assert p.now.title == "One"
        p.repeat("")
        p.skip(count=2)
        p._finished()
        assert p.paused
    asyncio.run(go())


@pytest.mark.parametrize("said,args", [
    ("skip two minutes", {"action": "seek", "seconds": 120}),
    ("go back 30 seconds", {"action": "seek", "seconds": -30}),
    ("rewind", {"action": "seek", "seconds": -15}),
    ("start it again", {"action": "seek", "seconds": 0, "absolute": True}),
    ("go back 3 songs", {"action": "previous", "count": 3}),
    ("loop this", {"action": "loop", "query": "song"}),
    ("loop the playlist", {"action": "loop", "query": "playlist"}),
    ("stop looping", {"action": "loop", "query": "off"}),
    ("what playlists have I got", {"action": "playlists"}),
])
def test_moving_and_looping_words(said, args):
    it = intents.match(said, datetime.now())
    assert (it.name, it.args) == ("music", args)


def test_favourites_genres_mixed_folders_and_noise_that_fades_out(settings, monkeypatch):
    async def go():
        p = player(settings, Board())
        for name in ("Jazz/A - One", "Jazz/B - Two", "White noise/White noise"):
            tone(p.library.folder / f"{name}.wav", 0.2)
        await p.play("jazz")
        assert {t.genre for t in p.queue} == {"jazz"}
        first = set()
        for _ in range(30):
            await p.play("jazz")
            first.add(p.now.title)
        assert first == {"One", "Two"}  # a different one first
        assert p.favourite() == f"Added {p.now.title} to your favourites."
        loved = p.now.title
        assert await p.play("my favourites") == "Playing your favourites." and [t.title for t in p.queue] == [loved]
        p.favourite(False)
        assert p.favourites() == []
        assert "three hours" in await p.play("white noise")
        assert p.loop == "all" and p.fade() == 1.0
        p.ends_at = time.monotonic() + music.FADE_S / 2
        assert 0.4 < p.fade() < 0.6
        await p.play("jazz")
        assert p.ends_at == 0.0 and p.loop == ""
    asyncio.run(go())


def test_music_dips_while_you_talk_stops_while_buddy_does_and_fades_back(settings, monkeypatch):
    monkeypatch.setattr(music, "SETTLE_S", 0.05)

    class Loud(Board):
        def __init__(self):
            super().__init__()
            self.peaks = []

        async def send_audio(self, seq, pcm):
            await super().send_audio(seq, pcm)
            self.peaks.append(int(np.abs(np.frombuffer(pcm, "<i2").astype(int)).max()))

    async def go():
        board = Loud()
        p = player(settings, board)
        tone(p.library.folder / "A - Long.wav", 8)
        await p.play("long")
        pump = asyncio.create_task(p._pump())
        await asyncio.sleep(0.4)
        loud = max(board.peaks)
        assert board.peaks[0] < loud / 2  # faded in
        board.state, n = "listening", len(board.peaks)
        await asyncio.sleep(0.6)
        assert p.playing and len(board.sent) == 2 and board.sent[-1]["type"] == "audio_start"  # restarted, quieter
        assert loud * 0.15 < board.peaks[-1] < loud * 0.3 and len(board.peaks) > n
        board.state = "idle"
        await asyncio.sleep(0.6)
        assert board.peaks[-1] > loud * 0.8
        board.state = "speaking"
        await asyncio.sleep(0.3)
        assert not p.playing
        pump.cancel()
    asyncio.run(go())


def test_every_folder_is_a_playlist_buddy_knows_by_name(settings, apis, claude):
    async def go():
        brain = make_brain(settings, apis, claude)
        p = player(settings, Board())
        brain.music = p
        for name in ("Epic/hollow", "Epic/company", "Loop/Loop", "Loop/ocean", "Afterglow/afterglow"):
            tone(p.library.folder / f"{name}.wav", 0.2)
        await p.scan()
        for said, want in (("epic", 2), ("loop", 2), ("my loop playlist", 2), ("afterglow", 1)):
            await p.play(said)
            assert len(p.queue) == want, said  # the folder, even when a song has the same name
        _, dynamic = await brain.system_parts()
        assert "Their music playlists (the folders): Afterglow, Epic, Loop." in dynamic
    asyncio.run(go())


class BigBoard(Board):
    def __init__(self):
        super().__init__()
        self.info = {"fw": "1.8.13", "spk_kb": 512}


def test_a_board_with_a_big_reservoir_is_kept_well_ahead_and_pause_is_still_instant(settings):
    async def go():
        for board, least, most in ((BigBoard(), 2.0, 4.6), (Board(), 0.5, 1.6)):
            p = player(settings, board)
            tone(p.library.folder / "long.wav", 30.0)
            await p.scan()
            await p.play("long")
            pump = asyncio.create_task(p._pump())
            await asyncio.sleep(2.0)
            ahead = p._stream["sent"] / (p._stream["rate"] * 2) - (time.monotonic() - p._stream["from"])
            assert least < ahead < most, ahead
            p.pause()
            await asyncio.sleep(0.5)
            stops = [m for m in board.sent if m["type"] == "stop_audio"]
            assert bool(stops) == bool(board.info.get("spk_kb")), "only the deep one has seconds to throw away"
            assert p.pos < 3.5, "carries on from what was heard, not from what was sent"
            pump.cancel()
    asyncio.run(go())


def test_the_end_of_the_last_song_is_not_cut_off(settings):
    async def go():
        board = BigBoard()
        p = player(settings, board)
        tone(p.library.folder / "short.wav", 0.4)
        await p.scan()
        await p.play("short")
        pump = asyncio.create_task(p._pump())
        await asyncio.sleep(1.5)
        assert not p.active and not [m for m in board.sent if m["type"] == "stop_audio"]
        pump.cancel()
    asyncio.run(go())
