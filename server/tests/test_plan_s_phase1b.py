"""Plan S, phase 1b: one music brain (buddy/nowplaying.py).

What went wrong on 20 Dec 2026, in made-up words close to the real ones:
- "Turn the music off." ... then "what software version are you?" got "The music's paused." although it had been
  stopped, and the song's tail made Buddy think music was still on for a couple of seconds.
- "Play X on Spotify." was answered "Playing X" with the name from a search, before Spotify had said it was playing it.
- "What's this?" could say one thing while the speaker, the stray-word check and the evening rundown believed another.
Now one object holds what's playing, who paused it and when, and every reader asks it.
"""
import asyncio
import json
import time

import httpx
import pytest

from buddy import selfknow
from buddy.music import Track
from buddy.nowplaying import ITEM_FRESH_S, NowPlaying
from buddy.spotify import Spotify
from tests.test_20dec_spotify_chat import api, sp
from tests.test_music import Board, player
from tests.test_plan_s_phase1a import feed, start
from tests.test_spotify_speaker import FakeSpeaker, _no_sleep, sound
from tests.test_claude import make_brain

run = asyncio.run


# ---------- the record itself ----------
def test_a_new_record_says_nothing_is_playing():
    n = NowPlaying()
    assert not n.on and n.describe() == "Nothing's playing right now." and n.playing_source == ""
    assert n.facts() == "NOW PLAYING: nothing."


def test_spotify_is_on_while_its_sound_is_heard_and_off_a_moment_after():
    t = [100.0]
    n = NowPlaying(clock=lambda: t[0])
    n.spotify_connected = True
    n.spotify_item("Paper Boats", "The Lanterns")
    n.spotify_sound()
    assert n.on and n.playing_source == "spotify" and n.describe() == "This is Paper Boats by The Lanterns, on Spotify."
    t[0] += 1.0
    assert n.on
    t[0] += 1.5  # silence for a couple of seconds: Spotify stopped (or paused in its own app)
    assert not n.on and n.describe() == "Nothing's playing right now."


def test_off_is_the_users_and_is_remembered():
    t = [500.0]
    n = NowPlaying(clock=lambda: t[0])
    n.spotify_connected = True
    n.spotify_item("Paper Boats", "The Lanterns")
    n.spotify_sound()
    n.user_stopped()
    assert not n.on and n.paused_by == "user" and n.since_user_stopped() == 0
    t[0] += 30
    assert n.since_user_stopped() == 30
    facts = n.facts()
    assert "stopped by Wells 30 seconds ago" in facts and "stays stopped until he asks" in facts


def test_the_folder_and_spotify_are_never_both_on():
    n = NowPlaying()
    n.spotify_connected = True
    n.folder(Track("/a.mp3", "Folder song", "Band"), True)
    assert n.playing_source == "folder" and n.describe() == "This is Folder song by Band."
    n.spotify_item("Paper Boats", "The Lanterns")
    n.spotify_sound()
    n.folder(Track("/a.mp3", "Folder song", "Band"), False)  # Spotify took over: the folder waits
    assert n.playing_source == "spotify" and n.paused_by == "buddy"


def test_a_web_sound_is_called_a_web_sound():
    n = NowPlaying()
    n.folder(Track("https://example.com/hum.mp3", "Spaceship hum"), True)
    assert n.playing_source == "radio" and "from the web" in n.facts()


def test_a_song_spotify_hasnt_confirmed_is_said_to_be_unconfirmed():
    n = NowPlaying()
    n.spotify_connected = True
    n.spotify_item("Paper Boats", "The Lanterns", confirmed=False)
    n.spotify_sound()
    assert "not confirmed" in n.facts()


def test_an_old_song_name_is_flagged_as_possibly_out_of_date():
    t = [10.0]
    n = NowPlaying(clock=lambda: t[0])
    n.spotify_connected = True
    n.spotify_item("Paper Boats", "The Lanterns")
    n.spotify_sound()
    assert "moved on" not in n.facts()
    t[0] += ITEM_FRESH_S + 1
    n.spotify_sound()
    assert "moved on" in n.facts()


# ---------- the folder player and the Spotify speaker write to it ----------
def test_the_folder_player_keeps_the_record(settings):
    p = player(settings, Board())
    p._set([Track("/a.mp3", "One", "Band"), Track("/b.mp3", "Two", "Band")])
    assert p.active and p.state.playing_source == "folder" and p.now_playing() == "This is One by Band."
    p.skip()
    assert p.now_playing() == "This is Two by Band."  # the record follows the song
    p.pause()  # "off"
    assert not p.active and p.state.paused_by == "user" and p.now_playing() == "Nothing's playing right now."
    run(p.play())  # "carry on"
    assert p.active and p.state.paused_by == ""


def test_the_speaker_reads_and_writes_the_same_record(settings):
    async def go():
        board, p, sp_, ctl, r, task = await start(settings)
        assert p.active and p.state.spotify_on and p.state.playing_source == "spotify"
        assert p.last_source == "spotify" and p.state.source == "spotify"
        p.pause()  # "off"
        assert not p.active and not p.state.on and p.state.paused_by == "user" and p.state.stopped_by_user_at > 0
        await feed(r, 8)  # the tail of the song
        assert not p.active  # still off: the tail is not music
        sp_.note_start()  # "play some music"
        assert p.state.paused_by == ""
        await feed(r, 16)
        assert p.active
        r.feed_eof()
        await task
    run(go())


def test_every_reader_asks_the_one_record(settings, claude, apis):
    """The stray-word check, the rundown guard, the hub, the lights: all say "music.active"."""
    async def go():
        board, p, sp_, ctl, r, task = await start(settings)
        board.state = "idle"
        hub_like = type("H", (), {"music": p})()
        from buddy.mouth import Mouth as Session
        assert Session.music_on(type("S", (), {"hub": hub_like})())  # what announce / the wake sound ask
        p.state.user_stopped()
        assert not Session.music_on(type("S", (), {"hub": hub_like})())
        r.feed_eof()
        await task
    run(go())


def test_claude_is_told_whats_playing_and_who_stopped_it(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.music = p = player(settings, Board())
    p._set([Track("/a.mp3", "One", "Band")])
    from buddy.brain import Conversation
    assert "NOW PLAYING: playing from the music folder: One by Band." in selfknow.fact_sheet(brain, Conversation(), "music")
    p.pause()
    assert "stopped by Wells" in selfknow.fact_sheet(brain, Conversation(), "music")
    assert "NOW PLAYING" in selfknow.fact_sheet(brain, Conversation())


# ---------- "Playing X" only once Spotify confirms, in Spotify's own words ----------
def spotify_says(calls, playing_item, is_playing=True, uri_ok=True):
    """A Spotify that reports what it's really playing."""
    base = api(calls)

    def handler(req: httpx.Request):
        if req.url.path == "/v1/me/player" and req.method == "GET":
            calls.append((req.method, req.url.path, {}, b""))
            body = {"is_playing": is_playing}
            if playing_item:
                body["item"] = playing_item
            return httpx.Response(200, json=body)
        if req.url.path == "/v1/me/player/currently-playing":
            calls.append((req.method, req.url.path, {}, b""))
            return httpx.Response(200, json={"item": playing_item} if playing_item else {})
        return base(req)
    return handler


FOUND = {"tracks": {"items": [{"name": "Paper Boats", "uri": "spotify:track:boats",
                               "artists": [{"name": "The Lanterns"}]}]},
         "artists": {"items": []}, "playlists": {"items": []}}


class Recording(FakeSpeaker):
    """A Spotify speaker that keeps what the record was told."""

    def __init__(self):
        super().__init__()
        self.items = []
        self.state = NowPlaying()
        real = self.state.spotify_item

        def note(title, artist="", context="", confirmed=True):
            self.items.append((title, artist))
            real(title, artist, context, confirmed)
        self.state.spotify_item = note

    def note_start(self):
        self.state.started("spotify")


def spotify_for(settings, monkeypatch, playing_item, is_playing=True):
    calls = []
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    handler = spotify_says(calls, playing_item, is_playing)
    settings.update({"spotify_client_id": "abc123"})
    s = Spotify(settings, httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json=FOUND) if req.url.path == "/v1/search" else handler(req))))
    s.state = {"refresh_token": "r", "access_token": "t", "expires_at": time.time() + 3600}
    s.speaker = rec = Recording()
    return s, rec, calls


def test_playing_is_said_in_spotifys_own_words_once_spotify_has_it(settings, monkeypatch):
    real = {"name": "Paper Boats - Extended Mix", "uri": "spotify:track:boats",
            "artists": [{"name": "The Lanterns"}, {"name": "ARI"}, {"name": "ItsArius"}]}
    s, rec, _ = spotify_for(settings, monkeypatch, real)
    said = run(s.play("paper boats by the lanterns"))
    assert said == "Playing Paper Boats - Extended Mix by The Lanterns, ARI on Spotify."
    assert rec.items == [("Paper Boats - Extended Mix", "The Lanterns, ARI")]  # and the one record was told


def test_a_relinked_song_still_counts_as_the_one_asked_for(settings, monkeypatch):
    real = {"name": "Paper Boats", "uri": "spotify:track:other-market", "linked_from": {"uri": "spotify:track:boats"},
            "artists": [{"name": "The Lanterns"}]}
    s, rec, _ = spotify_for(settings, monkeypatch, real)
    assert run(s.play("paper boats by the lanterns")) == "Playing Paper Boats by The Lanterns on Spotify."


def test_a_song_that_isnt_what_was_asked_for_isnt_claimed(settings, monkeypatch):
    """Spotify stays on the last song (the new one never started): don't say the new one's playing."""
    older = {"name": "Something Else", "uri": "spotify:track:old", "artists": [{"name": "Other"}]}
    s, rec, _ = spotify_for(settings, monkeypatch, older)
    said = run(s.play("paper boats by the lanterns"))
    assert "Playing" not in said and "hasn't started" in said
    assert rec.items == []  # the record isn't told a song nobody confirmed


def test_nothing_is_claimed_when_spotify_never_started(settings, monkeypatch):
    s, rec, _ = spotify_for(settings, monkeypatch, None, is_playing=False)
    said = run(s.play("paper boats by the lanterns"))
    assert "Playing" not in said and "hasn't started" in said
    assert rec.items == [] and not rec.state.on


def test_when_spotify_says_nothing_about_the_song_the_asked_for_name_is_used(settings, monkeypatch):
    s, rec, _ = spotify_for(settings, monkeypatch, None)  # playing, but no item in its answer
    assert run(s.play("paper boats by the lanterns")) == "Playing Paper Boats by The Lanterns on Spotify."


def test_whats_this_asks_spotify_and_updates_the_record(settings, monkeypatch):
    now = {"name": "Halo", "uri": "spotify:track:halo", "artists": [{"name": "Beyoncé"}]}
    s, rec, _ = spotify_for(settings, monkeypatch, now)
    assert run(s.now_playing()) == "This is Halo by Beyoncé."
    assert rec.items == [("Halo", "Beyoncé")]


def test_when_spotify_starts_its_own_name_for_the_song_goes_in_the_record(settings):
    async def go():
        board = Board()
        p = player(settings, board)
        sp_ = p.spotify
        asked = []

        class Ctl:
            connected = True

            async def refresh_now(self):
                asked.append(1)
                p.state.spotify_item("Halo", "Beyoncé")
        sp_.control = Ctl()
        r = asyncio.StreamReader()
        sp_.connected = True
        task = asyncio.create_task(sp_._pump(r))
        for _ in range(14):
            r.feed_data(sound())
            await asyncio.sleep(0.02)
        assert asked == [1] and p.now_playing() == "This is Halo by Beyoncé, on Spotify."  # once, not on every piece
        r.feed_eof()
        await task
    run(go())
