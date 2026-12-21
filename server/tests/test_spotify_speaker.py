"""Dec 2026: Spotify through the radio. The Spotify app on the Mac plays (librespot is refused song keys now), and
"Buddy Audio" (tools/audiotap.swift) hands its sound to Buddy, which streams it to the board; Spotify's controls pick
what plays. Nothing here touches the internet, builds the helper or uses the real Mac's Spotify (see conftest)."""
import asyncio
import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from buddy import spotify as spotify_mod
from buddy import spotify_speaker
from buddy.music import MusicPlayer, Track
from buddy.spotify import Spotify, SpotifyError
from tests.test_music import Board, player


def sound(seconds=0.05, rate=48000, loud=True):
    """What Buddy Audio sends: float32 stereo at the Mac's rate."""
    n = int(rate * seconds)
    x = (np.sin(2 * np.pi * 440 * np.arange(n) / rate) * (0.3 if loud else 0.0)).astype("<f4")
    return np.repeat(x, 2).tobytes()


class Controls:
    """Spotify's controls, as the Spotify class has them (pause and resume)."""
    connected = True

    def __init__(self):
        self.calls = []

    async def pause(self):
        self.calls.append("pause")

    async def resume(self):
        self.calls.append("resume")


def test_resampler_makes_mono_at_the_boards_rate():
    rs = spotify_speaker.Resampler(48000, 32000, 2)
    out = rs.process(rs.mono(sound(1.0)))
    assert abs(len(out) / 2 - 32000) < 800  # about a second of mono 16-bit at 32 kHz


def test_buddy_audio_connects_and_its_sound_is_heard(settings):
    p = player(settings)
    sp = p.spotify

    async def go():
        await sp.start()
        port = sp.server.sockets[0].getsockname()[1]
        _, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b'{"rate": 48000, "channels": 2, "format": "f32"}\n' + sound() * 4)
        await w.drain()
        await asyncio.sleep(0.2)
        assert sp.connected and sp.in_rate == 48000 and sp.heard_within(1)
        assert sp.status()["running"] and sp.status()["name"] == "Kitchen Mac"
        w.close()
        await asyncio.sleep(0.1)
        assert not sp.connected  # the helper went: Buddy knows
        await sp.stop()
    asyncio.run(go())


def test_spotify_sound_goes_to_the_board_stops_the_folder_and_carries_on_while_buddy_talks(settings):
    board = Board()
    p = player(settings, board)
    sp = p.spotify
    sp.control = ctl = Controls()
    p._set([Track("/x.mp3", "Folder song")])
    p.paused = False
    assert p.folder_active
    sp.stopped_at = -1e9  # the folder stopped Spotify a while ago; Spotify was started again since

    async def go():
        r = asyncio.StreamReader()
        sp.connected = True
        task = asyncio.create_task(sp._pump(r))
        for _ in range(12):
            r.feed_data(sound())
        await asyncio.sleep(0.2)
        assert board.got > 0 and sp.playing and sp.active and p.active
        assert not p.folder_active and p.last_source == "spotify"  # Spotify took over from the folder
        assert board.sent[0]["music"] and board.sent[0]["rate"] == 32000  # newer boards: 32 kHz
        board.state = "speaking"  # Buddy talks: nothing goes to the board; Spotify plays on underneath (never paused)
        got = board.got
        r.feed_data(sound())
        await asyncio.sleep(0.1)
        assert board.got == got and ctl.calls == [] and sp.active
        board.state = "idle"  # and it's heard again after
        r.feed_data(sound(loud=False))
        await asyncio.sleep(0.1)
        assert ctl.calls == []
        for _ in range(12):
            r.feed_data(sound())
        await asyncio.sleep(0.2)
        assert board.got > got
        await asyncio.sleep(spotify_speaker.GAP_S + 0.6)  # Spotify paused (only silence): the stream ends
        r.feed_data(sound(loud=False))
        await asyncio.sleep(0.1)
        assert not sp.playing and not sp.active and board.sent[-1]["type"] == "audio_end"
        r.feed_eof()
        await task
    asyncio.run(go())


def test_stop_and_off_pause_spotify(settings):
    p = player(settings, Board())
    sp = p.spotify
    sp.control = ctl = Controls()

    async def go():
        sp.connected, sp.last_sound = True, time.monotonic()
        assert p.active
        p.pause()  # "stop" / "off" / "pause"
        await asyncio.sleep(0.05)
        assert ctl.calls == ["pause"] and not sp.active
    asyncio.run(go())


# ---------- Spotify's controls (Web API, faked) ----------
class FakeSpeaker:
    def __init__(self, name="Kitchen Mac", heard=True):
        self.name, self.signed_in, self.error, self.connected, self.heard = name, True, "", True, heard

    async def ensure(self):
        return True

    def heard_within(self, _s):
        return self.heard

    def note_start(self):
        pass


def controls(settings, handler, speaker=None):
    settings.update({"spotify_client_id": "abc123"})
    s = Spotify(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    s.state = {"refresh_token": "r", "access_token": "t", "expires_at": time.time() + 3600}
    s.speaker = speaker or FakeSpeaker()
    return s


def devices_handler(calls, devices):
    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params), req.content))
        if req.url.path == "/v1/me/player/devices":
            return httpx.Response(200, json={"devices": devices})
        if req.url.path == "/v1/me/playlists":
            return httpx.Response(200, json={"items": [{"name": "Gym", "uri": "spotify:playlist:g"},
                                                      {"name": "Late Night Jazz", "uri": "spotify:playlist:j"}]})
        if req.url.path == "/v1/me/player" and req.method == "GET":
            return httpx.Response(200, json={"is_playing": True})
        return httpx.Response(204)
    return handler


def test_plays_on_the_macs_spotify_app_only(settings, monkeypatch):
    calls = []
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    s = controls(settings, devices_handler(calls, [
        {"id": "tv", "name": "Living Room TV", "is_active": True},
        {"id": "mac", "name": "Sam\u2019s MacBook", "is_active": False}]), FakeSpeaker("Sam's Macbook"))
    said = asyncio.run(s.play("my jazz playlist"))
    assert said == "Playing your Late Night Jazz playlist."
    play = next(c for c in calls if c[1] == "/v1/me/player/play")
    assert play[2]["device_id"] == "mac" and json.loads(play[3]) == {"context_uri": "spotify:playlist:j"}
    assert asyncio.run(s.playlist_names()) == "Your Spotify playlists are Gym and Late Night Jazz."


def test_opens_the_spotify_app_and_says_why_if_it_never_shows(settings, monkeypatch):
    opened = []
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(spotify_mod, "_open_spotify", lambda: opened.append(1))
    s = controls(settings, devices_handler([], [{"id": "tv", "name": "Living Room TV", "is_active": True}]))
    try:
        asyncio.run(s.skip())
        raise AssertionError("should have said why")
    except SpotifyError as e:
        assert opened and "Spotify app on the Mac" in str(e)  # never the TV


def test_no_sound_from_spotify_means_the_mac_needs_the_permission(settings, monkeypatch):
    calls = []
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(spotify_mod, "HEAR_WAIT_S", 0.05)
    s = controls(settings, devices_handler(calls, [{"id": "mac", "name": "Kitchen Mac", "is_active": True}]),
                 FakeSpeaker(heard=False))
    try:
        asyncio.run(s.play("my jazz playlist"))
        raise AssertionError("should have said about the permission")
    except SpotifyError as e:
        assert "Screen and System Audio Recording" in str(e) and "Buddy Audio" in str(e)
    assert any(c[1] == "/v1/me/player/pause" for c in calls)  # not left playing unheard on the Mac


async def _no_sleep(*_a, **_k):
    return None


# ---------- their taste: Buddy knows the songs they love ----------
def taste_handler(calls):
    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params), req.content))
        p = req.url.path
        if p == "/v1/me/top/artists":
            return httpx.Response(200, json={"items": [{"name": "Lincoln"}, {"name": "Nils Frahm"}]})
        if p == "/v1/me/top/tracks":
            return httpx.Response(200, json={"items": [{"name": "Gravity", "uri": "spotify:track:mine",
                                                        "artists": [{"name": "Lincoln"}]}]})
        if p == "/v1/me/tracks":
            return httpx.Response(200, json={"items": [{"track": {"name": "Says", "uri": "spotify:track:says",
                                                                  "artists": [{"name": "Nils Frahm"}]}}]})
        if p == "/v1/me/playlists":
            return httpx.Response(200, json={"items": [{"name": "Late Night Jazz", "uri": "spotify:playlist:j"}]})
        if p == "/v1/me/player/devices":
            return httpx.Response(200, json={"devices": [{"id": "mac", "name": "Kitchen Mac", "is_active": True}]})
        if p == "/v1/me/player" and req.method == "GET":
            return httpx.Response(200, json={"is_playing": True})
        if p == "/v1/search":
            return httpx.Response(200, json={"tracks": {"items": [
                {"name": "Gravity", "uri": "spotify:track:cover", "artists": [{"name": "Someone Else"}]},
                {"name": "Gravity (Live)", "uri": "spotify:track:live", "artists": [{"name": "Lincoln"}]}]}})
        return httpx.Response(204)
    return handler


def test_knows_their_taste_and_plays_their_version(settings, monkeypatch):
    calls = []
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    s = controls(settings, taste_handler(calls))
    asyncio.run(s.refresh_taste())
    line = s.taste_line()
    assert "Lincoln" in line and "Gravity by Lincoln" in line and "Says by Nils Frahm" in line and "Late Night Jazz" in line
    assert json.loads((settings.data_dir / "spotify_taste.json").read_text())["artists"][0] == "Lincoln"
    assert asyncio.run(s.play("gravity")) == "Playing Gravity by Lincoln on Spotify."  # their song, no search
    play = [c for c in calls if c[1] == "/v1/me/player/play"][-1]
    assert json.loads(play[3]) == {"uris": ["spotify:track:mine"]}
    s.taste["top"] = []  # not one of theirs: the search result by an artist they love comes first
    asyncio.run(s.play("gravity live"))
    play = [c for c in calls if c[1] == "/v1/me/player/play"][-1]
    assert json.loads(play[3]) == {"uris": ["spotify:track:live"]}


def test_claude_is_told_their_taste_and_that_music_is_spotify(settings, apis, claude):
    from buddy.brain import Conversation
    from tests.fakes import claude_message, claude_text
    from tests.test_llm_brain import make_brain, run
    brain = make_brain(settings, apis, claude)
    brain.music = SimpleNamespace(spotify=SimpleNamespace(control=SimpleNamespace(
        connected=True, taste_line=lambda: "Their Spotify (what they know and like): top artists Lincoln.")),
        active=False)
    claude.script = [claude_message(claude_text("Sure."))]
    run(brain.handle("what kind of music do i like", Conversation()))
    system = " ".join(" ".join(b["text"] for b in claude.requests[-1]["system"]).split())
    assert "top artists Lincoln" in system and "Music comes from their Spotify" in system


def test_buddy_audio_takes_only_spotify_muted_and_says_why_it_asks():
    src = spotify_speaker.SOURCE.read_text()
    assert '"com.spotify.client"' in src and "muteBehavior = .muted" in src and "isPrivate = true" in src
    assert "127.0.0.1" in src  # only ever talks to Buddy on this Mac
    assert "NSAudioCaptureUsageDescription" in spotify_speaker.INFO_PLIST


# ---------- the whole way, end to end: words -> Spotify's controls -> Buddy Audio -> the radio (all faked: no credits) ----------
class FakeHelper:
    """Buddy Audio, as Buddy sees it: connects to Buddy's port and sends Spotify's sound (only while 'playing')."""

    def __init__(self):
        self.playing = False
        self.task = None

    async def connect(self, sp):
        port = sp.server.sockets[0].getsockname()[1]
        _, self.w = await asyncio.open_connection("127.0.0.1", port)
        self.w.write(b'{"rate": 48000, "channels": 2, "format": "f32"}\n')
        self.task = asyncio.create_task(self._send())

    async def _send(self):
        while True:  # like the real tap (checked on the Mac): sound while Spotify plays, nothing at all otherwise
            if self.playing:
                self.w.write(sound())
                await self.w.drain()
            await asyncio.sleep(0.05)

    async def close(self):
        self.task.cancel()
        self.w.close()


def spotify_api(calls, helper, device="Kitchen Mac"):
    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params), req.content))
        p = req.url.path
        if p == "/v1/me/player/devices":
            return httpx.Response(200, json={"devices": [{"id": "tv", "name": "Living Room TV", "is_active": True},
                                                         {"id": "mac", "name": device, "is_active": False}]})
        if p == "/v1/me/playlists":
            return httpx.Response(200, json={"items": [{"name": "Late Night Jazz", "uri": "spotify:playlist:j"}]})
        if p == "/v1/me/player/play":
            helper.playing = True
        if p == "/v1/me/player/pause":
            helper.playing = False
        if p == "/v1/me/player" and req.method == "GET":
            return httpx.Response(200, json={"is_playing": helper.playing})
        return httpx.Response(204)
    return handler


def voice_setup(settings, apis, claude, board, helper, calls):
    from tests.test_llm_brain import make_brain
    brain = make_brain(settings, apis, claude)
    p = player(settings, board)  # the real music player, with the real Spotify part
    brain.music = p
    sp = p.spotify
    sp.control = controls(settings, spotify_api(calls, helper), sp)
    return brain, p, sp


def test_play_by_voice_reaches_the_radio_end_to_end(settings, apis, claude):
    from buddy.brain import Conversation
    board, helper, calls = Board(), FakeHelper(), []
    brain, p, sp = voice_setup(settings, apis, claude, board, helper, calls)

    async def go():
        await sp.start()
        await helper.connect(sp)
        reply = await brain.handle("play my jazz playlist on spotify", Conversation())
        assert reply.text == "Playing your Late Night Jazz playlist."
        play = next(c for c in calls if c[1] == "/v1/me/player/play")
        assert play[2]["device_id"] == "mac"  # the Mac's Spotify app, never the TV
        assert not any(c[2].get("device_id") == "tv" for c in calls)
        await asyncio.sleep(0.8)
        assert board.got > 0 and board.sent[0]["type"] == "audio_start" and board.sent[0]["music"]
        assert p.active and sp.playing and p.last_source == "spotify"
        assert claude.requests == []  # no Claude needed, so no credits
        reply = await brain.handle("stop", Conversation())  # "stop" means the music
        await asyncio.sleep(GAP_WAIT)
        assert not helper.playing and not p.active and board.sent[-1]["type"] == "audio_end"
        await helper.close()
        await sp.stop()
    asyncio.run(go())


GAP_WAIT = spotify_speaker.GAP_S + 0.8


def test_spotify_plays_on_while_buddy_speaks_and_is_heard_again_after_end_to_end(settings, apis, claude):
    from buddy.brain import Conversation
    board, helper, calls = Board(), FakeHelper(), []
    brain, p, sp = voice_setup(settings, apis, claude, board, helper, calls)

    async def go():
        await sp.start()
        await helper.connect(sp)
        await brain.handle("play my jazz playlist on spotify", Conversation())
        await asyncio.sleep(0.6)
        board.state = "speaking"  # Buddy answers something: nothing talks over it, Spotify isn't paused
        await asyncio.sleep(0.4)
        got = board.got
        assert helper.playing and sp.active  # still playing in the app, and still "on"
        await asyncio.sleep(0.3)
        assert board.got == got
        board.state = "idle"  # Buddy's done: the music is on the radio again
        await asyncio.sleep(1.0)
        assert helper.playing and board.got > got
        assert not [c for c in calls if c[1] in ("/v1/me/player/pause",)]
        await helper.close()
        await sp.stop()
    asyncio.run(go())


def test_buddy_restarting_the_helper_reconnects(settings):
    p = player(settings, Board())
    sp = p.spotify

    async def go():
        await sp.start()
        for _ in range(2):  # Buddy Audio goes away and comes back: Buddy takes it again
            h = FakeHelper()
            await h.connect(sp)
            await asyncio.sleep(0.15)
            assert sp.connected
            await h.close()
            await asyncio.sleep(0.15)
            assert not sp.connected
        await sp.stop()
    asyncio.run(go())


def test_no_helper_means_a_clear_answer_not_a_hang(settings, monkeypatch):
    p = player(settings, Board())
    sp = p.spotify
    sp.error = "couldn't set up Buddy Audio: Swift build failed"

    async def go():
        assert not await sp.ensure(wait_s=0.3)  # waits a moment, then gives up
    asyncio.run(go())
    calls = []
    s = controls(settings, devices_handler(calls, []), sp)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    try:
        asyncio.run(s.play("my jazz playlist"))
        raise AssertionError("should have said why")
    except SpotifyError as e:
        assert "Buddy Audio" in str(e)
    assert not any(c[1] == "/v1/me/player/play" for c in calls)  # never plays on the Mac's own speakers


def test_helper_is_only_rebuilt_when_its_code_changes(tmp_path, monkeypatch):
    """A rebuild makes macOS ask for the permission again, so it mustn't happen on every start."""
    REAL_BUILD_HELPER = spotify_speaker._build  # the real one (conftest stubs build_helper for every other test)
    runs = []

    def fake_run(cmd, **k):
        runs.append(cmd[0])
        if "swiftc" in cmd:
            out = cmd[cmd.index("-o") + 1]
            Path(out).write_text("binary")
        return SimpleNamespace(returncode=0, stdout="/sdk", stderr="")
    monkeypatch.setattr(spotify_speaker.subprocess, "run", fake_run)
    app = tmp_path / "Buddy Audio.app"
    REAL_BUILD_HELPER(app)
    assert (app / "Contents" / "Info.plist").exists() and "codesign" in runs
    runs.clear()
    REAL_BUILD_HELPER(app)
    assert runs == []  # nothing changed: no rebuild, no new permission prompt


@pytest.mark.skipif(not shutil.which("swiftc"), reason="no Swift compiler on this machine")
def test_the_real_helper_builds_on_this_mac(tmp_path):
    """Builds the real Buddy Audio with Xcode's compiler (free, about half a minute). Doesn't run it."""
    REAL_BUILD_HELPER = spotify_speaker._build  # the real one (conftest stubs build_helper for every other test)
    app = tmp_path / "Buddy Audio.app"
    REAL_BUILD_HELPER(app)
    exe = app / "Contents" / "MacOS" / "buddy-audio"
    assert exe.exists() and exe.stat().st_size > 10_000
    assert "NSAudioCaptureUsageDescription" in (app / "Contents" / "Info.plist").read_text()


def test_the_fake_controls_match_the_real_ones():
    """The fake used above must only have what the real Spotify class has (a missing resume() hid a bug once)."""
    for name in ("pause", "resume", "connected"):
        assert hasattr(Spotify, name)


# ---------- quicker, and mixes led by the artists they like for mixes ----------
def test_a_mix_leads_with_their_mix_artist_from_what_buddy_already_knows(settings, monkeypatch):
    calls = []
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    s = controls(settings, taste_handler(calls))
    asyncio.run(s.refresh_taste())
    settings.update({"spotify_mix_artists": "Nils Frahm"})
    calls.clear()
    assert asyncio.run(s.play("a mix")) == "Here's a mix of your favourites on Spotify."
    paths = [c[1] for c in calls]
    assert "/v1/me/top/tracks" not in paths  # known already: no waiting on Spotify for their top songs
    uris = json.loads([c for c in calls if c[1] == "/v1/me/player/play"][-1][3])["uris"]
    assert uris[0] == "spotify:track:says"  # the mix artist's song first
    assert "spotify:track:mine" in uris


def test_the_macs_device_is_remembered_between_commands(settings, monkeypatch):
    calls = []
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    s = controls(settings, devices_handler(calls, [{"id": "mac", "name": "Kitchen Mac", "is_active": True}]))

    async def go():
        await s.pause()
        await s.resume()
        await s.pause()
    asyncio.run(go())
    assert [c[1] for c in calls].count("/v1/me/player/devices") == 1


def test_pause_answering_200_without_json_isnt_an_error(settings):
    def handler(req):
        if req.url.path == "/v1/me/player/devices":
            return httpx.Response(200, json={"devices": [{"id": "mac", "name": "Kitchen Mac", "is_active": True}]})
        return httpx.Response(200, content=b"ok")  # what Spotify sent on 20 Dec 2026
    s = controls(settings, handler)
    assert asyncio.run(s.pause()) == ""


def test_a_mix_is_two_of_theirs_then_one_other():
    from buddy.spotify import mix
    assert mix([1, 2, 3, 4], ["a", "b"]) == [1, 2, "a", 3, 4, "b"]


def test_off_stays_off_even_with_the_songs_tail_still_arriving(settings):
    """20 Dec 2026 (twice): "off" paused Spotify, but the last moment of the song was still coming through while
    Buddy was busy, so Buddy took it for "paused while I speak" and restarted Spotify afterwards."""
    board = Board()
    p = player(settings, board)
    sp = p.spotify
    sp.control = ctl = Controls()

    async def go():
        r = asyncio.StreamReader()
        sp.connected = True
        task = asyncio.create_task(sp._pump(r))
        for _ in range(12):
            r.feed_data(sound())
        await asyncio.sleep(0.2)
        assert sp.playing
        board.state = "listening"  # "hey buddy, off": Buddy is busy hearing it
        p.pause()  # off
        for _ in range(6):  # the song's tail, still arriving after the pause
            r.feed_data(sound())
        await asyncio.sleep(0.2)
        board.state = "idle"  # Buddy's done
        r.feed_data(sound(loud=False))
        await asyncio.sleep(0.3)
        assert ctl.calls == ["pause"]  # paused once, and never started again
        r.feed_eof()
        await task
    asyncio.run(go())


def test_after_off_a_later_talk_turn_still_leaves_spotify_alone(settings):
    """Music they start again after "off" plays on while Buddy talks (and is never paused or restarted by Buddy)."""
    board = Board()
    p = player(settings, board)
    sp = p.spotify
    sp.control = ctl = Controls()

    async def go():
        r = asyncio.StreamReader()
        sp.connected = True
        sp.stopped_at = time.monotonic() - spotify_speaker.STOP_HOLD_S - 1  # "off" was a while ago
        task = asyncio.create_task(sp._pump(r))
        for _ in range(12):
            r.feed_data(sound())
        await asyncio.sleep(0.2)
        board.state = "speaking"
        r.feed_data(sound())
        await asyncio.sleep(0.1)
        board.state = "idle"
        r.feed_data(sound(loud=False))
        await asyncio.sleep(0.1)
        assert ctl.calls == [] and sp.active
        r.feed_eof()
        await task
    asyncio.run(go())
