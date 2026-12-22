"""22 Dec 2026: "I ask it for a song and then it plays some random song that has something related in the name", and the
music not stopping, skipping or changing when told. The search results are cut-down copies of what Spotify really gives."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from buddy import song_pick, spotify_speaker
from buddy.nowplaying import NowPlaying
from buddy.spotify import Spotify

from test_spotify_speaker import FakeSpeaker, _no_sleep

ALL = ["track", "artist", "album", "playlist"]


def t(name, by, album=""):
    return {"name": name, "uri": f"spotify:track:{name}/{by}", "artists": [{"name": b} for b in by.split(", ")],
            "album": {"name": album}}


def a(*names):
    return [{"name": n, "uri": f"spotify:artist:{n}"} for n in names]


def al(name, by):
    return {"name": name, "uri": f"spotify:album:{name}/{by}", "artists": [{"name": by}]}


def pl(*names):
    return [{"name": n, "uri": f"spotify:playlist:{n}", "owner": {"display_name": "someone"}} for n in names]


def found(tracks=(), artists=(), albums=(), playlists=()):
    return {"tracks": {"items": list(tracks)}, "artists": {"items": list(artists)}, "albums": {"items": list(albums)},
            "playlists": {"items": [None, *playlists]}}  # (Spotify really does put empty ones in)


CASES = [
    # the famous song, not an unknown band of the same name
    ("hello", found([t("Hello", "Adele"), t("Hello", "Martin Solveig")], a("Helloween", "Hello")), "track", "Hello/Adele"),
    ("bohemian rapsody", found([t("Bohemian Rhapsody", "Queen")], a("Queen", "BOHEMIAN RAPSODY")), "track",
     "Bohemian Rhapsody/Queen"),
    # not a stranger's playlist called that
    ("gravity by john mayer", found([t("Gravity", "John Mayer")], a("John Mayer"), (), pl("gravity by john mayer")),
     "track", "Gravity/John Mayer"),
    # an artist is still an artist, however it's spelt
    ("blur", found([t("Song 2", "Blur"), t("Blur", "Aldae")], a("Blur")), "artist", "Blur"),
    ("fred again", found([t("adore u", "Fred again.., Obongjayar")], a("Fred again..", "Fred V")), "artist", "Fred again.."),
    ("the weekend", found([t("Starboy", "The Weeknd"), t("The Weekend - Radio Edit", "Michael Gray")],
                          a("The Weeknd", "The Weekend")), "artist", "The Weeknd"),
    ("beatles", found([t("Yesterday", "The Beatles")], a("The Beatles")), "artist", "The Beatles"),
    # an album
    ("abbey road", found([t("Golden Slumbers", "The Beatles", "Abbey Road (Remastered)"), t("Abbey Road", "Diana Herrera")],
                         a("Abbey Road"), [al("Abbey Road (Remastered 2009)", "The Beatles")]), "album",
     "Abbey Road (Remastered 2009)/The Beatles"),
    # covers, karaoke and live takes only when asked for
    ("dreams by fleetwood mac", found([t("Dreams (By Fleetwood Mac) - Instrumental", "ZZang KARAOKE"),
                                       t("Dreams - 2004 Remaster", "Fleetwood Mac")]), "track",
     "Dreams - 2004 Remaster/Fleetwood Mac"),
    ("live forever", found([t("Live Forever - Live at Wembley", "Oasis"), t("Live Forever", "Oasis")]), "track",
     "Live Forever/Oasis"),
    ("gravity live by john mayer", found([t("Gravity", "John Mayer"), t("Gravity - Live in LA", "John Mayer")]), "track",
     "Gravity - Live in LA/John Mayer"),
    # the artist without "by"; said a little wrong; names that begin with "some"
    ("dreams fleetwood mac", found([t("Dreams", "The Cranberries"), t("Dreams", "Fleetwood Mac")]), "track",
     "Dreams/Fleetwood Mac"),
    ("space and time by linux", found([t("Space And Time", "The Verve"), t("Space & Time", "ItsArius, Lynnic")]), "track",
     "Space & Time/ItsArius, Lynnic"),
    ("mister brightside", found([t("Mr. Brightside", "The Killers")], a("Mister Brightside")), "track",
     "Mr. Brightside/The Killers"),
    ("some nights", found([t("Some Nights", "fun.")], (), (), pl("Nights")), "track", "Some Nights/fun."),
    # a mood is a playlist
    ("some jazz", found([t("Jazz", "Nobody")], a("Jazz"), (), pl("Jazz Favourites")), "playlist", "Jazz Favourites"),
    ("christmas songs", found([t("Last Christmas", "Wham!")], a("Christmas Songs"), (), pl("Xmas")), "playlist", "Xmas"),
]


@pytest.mark.parametrize("said,got,kind,uri", CASES, ids=[c[0] for c in CASES])
def test_what_they_asked_for_is_what_is_picked(said, got, kind, uri):
    pick = song_pick.best(got, said, ALL)
    assert pick and (pick[0], pick[1][0]["uri"]) == (kind, f"spotify:{kind}:{uri}")


@pytest.mark.parametrize("said,got", [
    ("happy", found([t("Happy Birthday", "Stevie Wonder"), t("Happiness Is So Sad", "Swedish House Mafia")])),
    ("the sad one by adele", found([t("Hometown Glory", "Adele"), t("Sad Song", "Oasis")], a("Adele"))),
    ("gravity by john mayer", found([t("Gravity", "Someone Else")])),
    ("umbrella", found([t("Diamonds", "Rihanna")], a("Rihanna"))),
    ("wonderwall", found([t("Wonderwall (Karaoke Version)", "Sing King Karaoke")])),
    ("golden hour drive", found([t("Golden", "HUNTR/X"), t("Golden Hour", "JVKE")])),
])
def test_only_related_is_never_played(said, got):
    assert song_pick.best(got, said, ALL) is None


def test_two_famous_songs_of_one_name_are_asked_about_and_unknown_ones_arent():
    tracks = [t("Dreams", "The Cranberries"), t("Dreams", "ALPHA 9"), t("Dreams - 2004 Remaster", "Fleetwood Mac")]
    got = found(tracks, a("The Cranberries", "Fleetwood Mac"))
    assert song_pick.second(tracks[0], tracks, got)["artists"][0]["name"] == "Fleetwood Mac"
    assert song_pick.second(tracks[0], tracks[:2], got) is None


# ---------- the whole of play(), with a pretend Spotify ----------
def rig(settings, monkeypatch, searches, now=None, own=()):
    """`searches`: what each search gives, by its words. `now`: what the pretend player says it's playing."""
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    calls = []

    def handler(req: httpx.Request):
        p = req.url.path.removeprefix("/v1")
        calls.append((req.method, p, dict(req.url.params), req.content))
        if p == "/me/player/devices":
            return httpx.Response(200, json={"devices": [{"id": "mac", "name": "Kitchen Mac", "is_active": True}]})
        if p == "/me/playlists":
            return httpx.Response(200, json={"items": pl(*own)})
        if p == "/search":
            return httpx.Response(200, json=searches.get(req.url.params["q"], found()))
        if p == "/me/library/contains":
            return httpx.Response(200, json=[False] * len(req.url.params["uris"].split(",")))
        if p == "/me/player" and req.method == "GET":
            return httpx.Response(200, json={"is_playing": True, **(now or {})})
        if p == "/me/player/next" and now and now.get("last"):
            return httpx.Response(403, json={"error": {"message": "Player command failed: Restriction violated"}})
        return httpx.Response(204)
    settings.update({"spotify_client_id": "abc123"})
    s = Spotify(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    s.state = {"refresh_token": "r", "access_token": "t", "expires_at": time.time() + 3600}
    s.speaker = FakeSpeaker()
    s.taste = {"at": time.time()}
    return s, calls


def played(calls):
    return [json.loads(c[3]) for c in calls if c[1] == "/me/player/play" and c[3]]


def test_their_own_playlist_doesnt_steal_a_song(settings, monkeypatch):
    hello = found([t("Hello", "Adele")])
    s, calls = rig(settings, monkeypatch, {"hello": hello}, own=("Hello Summer", "Late Night Jazz"))
    assert asyncio.run(s.play("hello")) == "Playing Hello by Adele on Spotify."
    assert asyncio.run(s.play("my jazz playlist")) == "Playing your Late Night Jazz playlist."
    assert asyncio.run(s.play("some jazz")) == "Playing your Late Night Jazz playlist."


def test_a_buried_song_is_looked_for_again_by_title_and_artist(settings, monkeypatch):
    s, calls = rig(settings, monkeypatch, {"levels by avicii": found([t("Rebels", "Mat Ryxx")]),
                                           'track:"levels" artist:"avicii"': found([t("Levels", "Avicii")])})
    assert asyncio.run(s.play("levels by avicii")) == "Playing Levels by Avicii on Spotify."


def test_a_song_queued_by_name_follows_the_same_rules(settings, monkeypatch):
    s, calls = rig(settings, monkeypatch, {"umbrella": found([t("Diamonds", "Rihanna")])})
    assert "couldn't find" in asyncio.run(s.play_next("umbrella"))
    assert not [c for c in calls if c[1] == "/me/player/queue"]


def test_an_artist_that_wont_start_plays_only_their_songs(settings, monkeypatch):
    got = {"oasis": found([t("Wonderwall", "Oasis")], a("Oasis")),
           'artist:"Oasis"': found([t("Supersonic", "Oasis"), t("Oasis Dreams", "Someone")])}
    now = {"item": t("Supersonic", "Oasis")}  # (the player never takes the artist: only the song that comes after)
    s, calls = rig(settings, monkeypatch, got, now)
    assert asyncio.run(s.play("oasis")) == "Here's some Oasis on Spotify."
    assert played(calls)[-1] == {"uris": ["spotify:track:Supersonic/Oasis"]}


def test_changing_the_song_isnt_claimed_while_the_old_one_is_still_on(settings, monkeypatch):
    old = {"item": t("Old One", "Someone")}  # a single song has no playlist: it used to pass for the new playlist
    s, calls = rig(settings, monkeypatch, {}, old, own=("Late Night Jazz",))
    assert "hasn't started" in asyncio.run(s.play("my jazz playlist"))
    assert "wouldn't start the DJ" in asyncio.run(s.play("the dj"))


def test_another_copy_of_the_same_song_counts_as_playing(settings, monkeypatch):
    now = {"item": {**t("Hello", "Adele"), "uri": "spotify:track:the-album-copy"}}
    s, calls = rig(settings, monkeypatch, {"hello": found([t("Hello", "Adele")])}, now)
    assert asyncio.run(s.play("hello")) == "Playing Hello by Adele on Spotify."


def test_skipping_past_the_last_song_says_so(settings, monkeypatch):
    s, _ = rig(settings, monkeypatch, {}, {"last": True})
    assert asyncio.run(s.skip()) == "That was the last one."
    s, _ = rig(settings, monkeypatch, {})
    assert asyncio.run(s.skip()) == ""


# ---------- stop, pause and skip ----------
class Ctl:
    connected = True

    def __init__(self):
        self.asked = []

    async def pause(self):
        self.asked.append("pause")

    async def skip(self, back=False):
        self.asked.append("previous" if back else "next")
        return ""


def test_stop_said_before_the_song_is_heard_still_stops_it(settings):
    from test_spotify_speaker import Board, player
    p = player(settings, Board())
    p.spotify.control = ctl = Ctl()
    assert not p.stoppable

    async def go():
        p.spotify.note_start()  # "play Hello" has gone to Spotify, and no sound has come yet
        assert not p.active and p.stoppable
        p.pause()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert ctl.asked == ["pause"] and not p.stoppable
    asyncio.run(go())


def test_a_pause_spotify_ignored_is_asked_again(settings, monkeypatch):
    from test_spotify_speaker import Board, player, sound
    monkeypatch.setattr(spotify_speaker, "STOP_HOLD_S", 0.1)
    p = player(settings, Board())
    p.spotify.control = ctl = Ctl()

    async def go():
        sp, r = p.spotify, asyncio.StreamReader()
        sp.connected = True
        task = asyncio.create_task(sp._pump(r))

        async def hear(n):
            for _ in range(n):
                r.feed_data(sound())
                await asyncio.sleep(0.02)
        await hear(5)
        p.pause()
        await hear(9)  # ...and the music just carries on
        assert ctl.asked.count("pause") >= 2 and not p.active
        r.feed_eof()
        await task
    asyncio.run(go())


def test_next_works_while_spotify_is_paused_or_between_songs(settings, apis, claude):
    from test_llm_brain import make_brain
    from test_spotify_speaker import Board, player
    brain = make_brain(settings, apis, claude)
    brain.music = p = player(settings, Board())
    p.spotify.control = ctl = Ctl()
    p.last_source = "spotify"
    assert not p.active
    assert asyncio.run(brain._music({"action": "next"})) == "" and ctl.asked == ["next"]


def test_a_song_that_isnt_there_goes_back_to_claude_with_the_right_advice(settings, apis, claude):
    from test_llm_brain import make_brain
    brain = make_brain(settings, apis, claude)

    async def none(a):
        return "I couldn't find anything called the sad one on Spotify."
    brain._music = none
    said, _, _ = asyncio.run(brain.tool_music({"action": "play", "query": "the sad one"}, None, {}))
    assert "real name" in said and "folder" not in said
