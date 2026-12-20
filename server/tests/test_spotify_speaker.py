"""Dec 2026: Spotify is back, as a speaker called "Buddy" (librespot) whose sound goes to the radio, plus Spotify's
controls so "play my jazz playlist on Spotify" works. Nothing here touches the internet or runs librespot."""
import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import numpy as np

from buddy import spotify_speaker
from buddy.music import MusicPlayer, Track
from buddy.spotify import Spotify, SpotifyError
from tests.test_music import Board, player


def pcm(seconds=0.05, rate=44100):
    x = (np.sin(2 * np.pi * 440 * np.arange(int(rate * seconds)) / rate) * 8000).astype("<i2")
    return np.repeat(x, 2).tobytes()  # stereo, as librespot sends it


class FakeProc:
    """librespot: sound on stdout, its log on stderr."""

    def __init__(self):
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        self.returncode = None

    def terminate(self):
        self.returncode = 0
        self.stdout.feed_eof()
        self.stderr.feed_eof()

    async def wait(self):
        return 0


def signed_in(settings):
    (settings.data_dir / "librespot").mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "librespot" / "credentials.json").write_text("{}")


def test_resampler_makes_mono_at_the_boards_rate():
    out = spotify_speaker.Resampler(32000).process(pcm(1.0))
    assert abs(len(out) / 2 - 32000) < 800  # about a second of mono 16-bit at 32 kHz


def test_never_starts_or_opens_a_login_until_signed_in(settings, monkeypatch):
    p = player(settings)
    started = []

    async def fake_exec(*a, **k):
        started.append(a)
        return FakeProc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(spotify_speaker, "find_librespot", lambda: "/opt/homebrew/bin/librespot")

    async def go():
        await p.spotify.start()
        assert not started and "signed in" in p.spotify.error
        signed_in(settings)
        await p.spotify.start()
        assert started and "--enable-oauth" not in started[0] and started[0][started[0].index("--name") + 1] == "Buddy"
        assert "--backend" in started[0] and "pipe" in started[0]
        await p.spotify.stop()
    asyncio.run(go())


def test_spotify_sound_goes_to_the_board_stops_the_folder_and_waits_while_buddy_talks(settings):
    board = Board()
    p = player(settings, board)
    sp = p.spotify
    p._set([Track("/x.mp3", "Folder song")])
    p.paused = False
    assert p.folder_active

    async def go():
        sp.proc = FakeProc()
        sp.task = asyncio.create_task(sp._pump())
        sp.err_task = asyncio.create_task(sp._read_log())
        sp.proc.stderr.feed_data(b"[2026-12-20T15:00:00Z INFO  librespot_playback::player] Loading <So What> with "
                                 b"Spotify URI <spotify:track:abc>\n")
        for _ in range(10):
            sp.proc.stdout.feed_data(pcm())
        await asyncio.sleep(0.3)
        assert board.got > 0 and sp.playing and sp.active and p.active
        assert not p.folder_active  # Spotify took over from the folder
        assert board.sent[0]["music"] and board.sent[0]["rate"] == 32000  # newer boards: 32 kHz
        assert "So What" in p.now_playing()
        board.state = "speaking"  # Buddy talks: nothing more goes to the board, Spotify waits
        await asyncio.sleep(0.2)
        got = board.got
        sp.proc.stdout.feed_data(pcm())
        await asyncio.sleep(0.3)
        assert board.got == got and sp.active  # still "on", waiting
        board.state = "idle"
        await asyncio.sleep(0.3)
        assert board.got > got  # and carries on after
        await asyncio.sleep(spotify_speaker.GAP_S + 1.0)  # Spotify paused (no sound): the stream ends
        assert not sp.playing and not sp.active and board.sent[-1]["type"] == "audio_end"
        await sp.stop()
    asyncio.run(go())


def test_stop_without_spotifys_controls_restarts_the_speaker(settings):
    p = player(settings, Board())
    sp = p.spotify
    restarted = []

    async def fake_restart():
        restarted.append(1)
    sp._restart = fake_restart

    async def go():
        sp.proc, sp.last_sound = FakeProc(), time.monotonic()
        assert p.active
        p.pause()  # "stop" / "off" / "pause"
        await asyncio.sleep(0.05)
        assert restarted and not sp.active
    asyncio.run(go())


# ---------- Spotify's controls (Web API, faked) ----------
def controls(settings, handler, speaker_name="Buddy"):
    settings.update({"spotify_client_id": "abc123"})
    s = Spotify(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    s.state = {"refresh_token": "r", "access_token": "t", "expires_at": time.time() + 3600}
    s.speaker = SimpleNamespace(name=speaker_name, binary="/x", signed_in=True, running=True)
    return s


def test_plays_their_own_playlist_on_buddy_only(settings, monkeypatch):
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params), req.content))
        if req.url.path == "/v1/me/player/devices":
            return httpx.Response(200, json={"devices": [
                {"id": "tv", "name": "Living Room TV", "is_active": True},
                {"id": "bud", "name": "Buddy", "is_active": False}]})
        if req.url.path == "/v1/me/playlists":
            return httpx.Response(200, json={"items": [{"name": "Gym", "uri": "spotify:playlist:g"},
                                                      {"name": "Late Night Jazz", "uri": "spotify:playlist:j"}]})
        if req.url.path == "/v1/me/player" and req.method == "GET":
            return httpx.Response(200, json={"is_playing": True})
        return httpx.Response(204)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    s = controls(settings, handler)
    said = asyncio.run(s.play("my jazz playlist"))
    assert said == "Playing your Late Night Jazz playlist."
    play = next(c for c in calls if c[1] == "/v1/me/player/play")
    assert play[2]["device_id"] == "bud" and json.loads(play[3]) == {"context_uri": "spotify:playlist:j"}
    assert asyncio.run(s.playlist_names()) == "Your Spotify playlists are Gym and Late Night Jazz."


def test_no_buddy_speaker_says_why_rather_than_playing_on_the_tv(settings):
    def handler(req):
        return httpx.Response(200, json={"devices": [{"id": "tv", "name": "Living Room TV", "is_active": True}]})
    s = controls(settings, handler)
    try:
        asyncio.run(s.skip())
        raise AssertionError("should have said why")
    except SpotifyError as e:
        assert "pick Buddy" in str(e)


async def _no_sleep(*_a, **_k):
    return None
