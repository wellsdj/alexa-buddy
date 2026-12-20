"""Dec 2026: Spotify through the radio. The Spotify app on the Mac plays (librespot is refused song keys now), and
"Buddy Audio" (tools/audiotap.swift) hands its sound to Buddy, which streams it to the board; Spotify's controls pick
what plays. Nothing here touches the internet, builds the helper or uses the real Mac's Spotify (see conftest)."""
import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import numpy as np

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


def test_spotify_sound_goes_to_the_board_stops_the_folder_and_pauses_while_buddy_talks(settings):
    board = Board()
    p = player(settings, board)
    sp = p.spotify
    sp.control = ctl = Controls()
    p._set([Track("/x.mp3", "Folder song")])
    p.paused = False
    assert p.folder_active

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
        board.state = "speaking"  # Buddy talks: nothing goes to the board, and Spotify's paused
        got = board.got
        r.feed_data(sound())
        await asyncio.sleep(0.1)
        assert board.got == got and ctl.calls == ["pause"] and sp.active
        board.state = "idle"  # and carries on after
        r.feed_data(sound(loud=False))
        await asyncio.sleep(0.1)
        assert ctl.calls == ["pause", "resume"]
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
