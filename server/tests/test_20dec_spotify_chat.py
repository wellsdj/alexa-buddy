"""The 20 Dec 2026 evening chat, replayed: each thing that went wrong, so it can't quietly come back.

- "Play the DJ mode on Spotify" played "Django" and then "Stick to the Models" (a search for the words).
- "Play my top favourite artists" played "Favourite Things" by Big Brovaz.
- "... my favourite artist on Spotify" got "Playing Dina on Spotify" with nothing played at all.
- "Hey buddy" over the music was heard as "Yeah", and Buddy said "I'm here if you need me" and stopped listening.
- The evening rundown cut in as Spotify started, with "Evening." out of nowhere.
(The "off" that turned itself back on is in test_spotify_speaker.py.)
"""
import asyncio
import json
import time

import httpx

from buddy import moments, spotify
from buddy.brain import MUSIC_ASKED, MUSIC_CLAIM, Conversation
from buddy.spotify import Spotify

from test_spotify_speaker import FakeSpeaker, _no_sleep


def api(calls, search=None, playing=True, taste_artists=("Lynnic", "Aaron Decay")):
    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params), req.content))
        p = req.url.path
        if p == "/v1/me/player/devices":
            return httpx.Response(200, json={"devices": [{"id": "mac", "name": "Kitchen Mac", "is_active": True}]})
        if p == "/v1/me/playlists":
            return httpx.Response(200, json={"items": []})
        if p == "/v1/me/player" and req.method == "GET":
            return httpx.Response(200, json={"is_playing": playing})
        if p == "/v1/search":
            q = req.url.params.get("q", "").lower()
            if q.startswith("artist:") or "lynnic" in q:
                return httpx.Response(200, json={
                    "artists": {"items": [{"name": "Lynnic", "uri": "spotify:artist:lyn"}]},
                    "tracks": {"items": [{"name": "Says", "uri": "spotify:track:says",
                                          "artists": [{"name": "Lynnic"}]}]},
                    "playlists": {"items": []}})
            return httpx.Response(200, json=search or {"tracks": {"items": []}, "artists": {"items": []},
                                                       "playlists": {"items": []}})
        if p in ("/v1/me/top/tracks", "/v1/me/tracks"):
            return httpx.Response(200, json={"items": [{"name": "Mine", "uri": "spotify:track:mine",
                                                        "artists": [{"name": "Lynnic"}]}]})
        if p == "/v1/me/top/artists":
            return httpx.Response(200, json={"items": [{"name": a} for a in taste_artists]})
        return httpx.Response(204)
    return handler


def sp(settings, handler, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    settings.update({"spotify_client_id": "abc123"})
    s = Spotify(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    s.state = {"refresh_token": "r", "access_token": "t", "expires_at": time.time() + 3600}
    s.speaker = FakeSpeaker()
    s.taste = {"artists": ["Lynnic", "Aaron Decay", "ItsArius"]}
    return s


def played(calls):
    return [json.loads(c[3] or b"{}") for c in calls if c[1] == "/v1/me/player/play" and c[3]]


DJANGO = {"tracks": {"items": [{"name": "Django", "uri": "spotify:track:django",
                                "artists": [{"name": "The Modern Jazz Quartet"}]}]},
          "artists": {"items": []}, "playlists": {"items": []}}


# ---------- DJ ----------
def test_dj_mode_plays_spotifys_dj_not_a_search(settings, monkeypatch):
    for said in ("the DJ mode on c um", "the DJ mode", "DJ", "my DJ", "Spotify DJ", "the D.J. please"):
        calls = []
        s = sp(settings, api(calls, DJANGO), monkeypatch)
        assert asyncio.run(s.play(said)) == "Here's your Spotify DJ.", said
        assert played(calls) == [{"context_uri": spotify.DJ_URI}]
        assert not [c for c in calls if c[1] == "/v1/search"]


def test_a_dj_that_wont_start_says_so_and_plays_nothing_else(settings, monkeypatch):
    calls = []
    s = sp(settings, api(calls, DJANGO, playing=False), monkeypatch)
    said = asyncio.run(s.play("the DJ mode"))
    assert "wouldn't start the DJ" in said and "tap DJ" in said
    assert all(p == {"context_uri": spotify.DJ_URI} for p in played(calls))  # never a random song instead


def test_dj_khaled_is_still_an_artist():
    assert not spotify._is_dj("DJ Khaled") and not spotify._is_dj("Django") and not spotify._is_dj("some dj music")


# ---------- a search that found nothing like their words ----------
def test_a_result_without_their_words_is_not_played(settings, monkeypatch):
    calls = []
    s = sp(settings, api(calls, DJANGO), monkeypatch)
    said = asyncio.run(s.play("the bingo mode thing"))
    assert played(calls) == []
    assert "closest was Django by The Modern Jazz Quartet" in said and "haven't played it" in said


def test_a_mech_is_not_an_unrelated_song(settings, monkeypatch):
    calls = []
    found = {"tracks": {"items": [{"name": "I Like You So Much Better When You're Naked", "uri": "spotify:track:x",
                                   "artists": [{"name": "Ida Maria"}]}]}, "artists": {"items": []},
             "playlists": {"items": []}}
    s = sp(settings, api(calls, found), monkeypatch)
    assert "haven't played it" in asyncio.run(s.play("like a mech for me"))
    assert played(calls) == []


def test_a_real_match_still_plays(settings, monkeypatch):
    calls = []
    found = {"tracks": {"items": [{"name": "Halo", "uri": "spotify:track:halo", "artists": [{"name": "Beyoncé"}]}]},
             "artists": {"items": []}, "playlists": {"items": []}}
    s = sp(settings, api(calls, found), monkeypatch)
    assert asyncio.run(s.play("beyonce")) == "Playing Halo by Beyoncé on Spotify."
    assert played(calls) == [{"uris": ["spotify:track:halo"]}]


def test_an_artist_they_listen_to_isnt_an_excuse_for_a_random_song(settings, monkeypatch):
    calls = []
    found = {"tracks": {"items": [{"name": "Says", "uri": "spotify:track:says2", "artists": [{"name": "Lynnic"}]}]},
             "artists": {"items": []}, "playlists": {"items": []}}
    s = sp(settings, api(calls, found), monkeypatch)
    assert "haven't played it" in asyncio.run(s.play("that tune from the summer"))  # (22 Dec 2026: it used to play it)
    assert played(calls) == []


# ---------- "my favourite artist(s)" ----------
def test_my_top_favourite_artists_plays_their_mix_not_favourite_things(settings, monkeypatch):
    calls = []
    found = {"tracks": {"items": [{"name": "Favourite Things", "uri": "spotify:track:ft",
                                   "artists": [{"name": "Big Brovaz"}]}]}, "artists": {"items": []},
             "playlists": {"items": []}}
    s = sp(settings, api(calls, found), monkeypatch)
    said = asyncio.run(s.play("my top favourite artists then"))
    assert "spotify:track:ft" not in str(played(calls))
    assert "favourites" in said.lower()


def test_my_favourite_artist_plays_their_top_artist(settings, monkeypatch):
    calls = []
    s = sp(settings, api(calls), monkeypatch)
    said = asyncio.run(s.play("my favourite artist"))
    assert "Lynnic" in said and "your top artist" in said
    assert "Favourite" not in str([c[2].get("q") for c in calls if c[1] == "/v1/search"])


# ---------- "Playing Dina on Spotify" with nothing played ----------
def test_a_spotify_ask_counts_as_music_for_the_claim_check():
    assert MUSIC_ASKED.search("Dina my favorite artist on Spotify.")
    assert MUSIC_CLAIM.search("Playing Dina on Spotify.")


# ---------- "hey buddy" heard as "yeah" ----------
def test_hey_buddy_heard_as_yeah_keeps_listening(settings):
    from buddy.brain import Brain
    b = Brain.__new__(Brain)
    b.settings = settings
    conv = Conversation()
    r = Brain._stray(b, "Yeah.", conv, {"woken": True})
    assert r.text == "Yes?" and r.follow_up
    r = Brain._stray(b, "Yeah.", Conversation(), {"woken": False})  # not woken: still the gentle line
    assert r is not None and "here if you need me" in r.text


# ---------- the evening rundown ----------
def test_the_evening_rundown_says_why_its_talking():
    text = moments.unprompted(moments.build("evening", homework=["maths"]))
    assert text == "By the way, I've got something to tell you. For tomorrow: maths."
    assert moments.unprompted("") == ""
