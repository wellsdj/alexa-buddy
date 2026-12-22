"""Plan S phase 7a: Spotify extras: play next, likes, what was played, a song by its words."""
from __future__ import annotations

import asyncio
from datetime import datetime

from buddy import listening_days
from buddy.spotify import Spotify, SpotifyError


class Fake(Spotify):
    def __init__(self):
        self.calls, self.last_error, self.playing_item = [], "", {"id": "t1", "uri": "spotify:track:t1", "name": "Blue Door",
                                                                  "artists": [{"name": "The Bees"}]}
        self.taste, self.state = {}, {}

    async def _api(self, method, path, **kw):
        self.calls.append((method, path, kw.get("params")))
        if path == "/search":
            return {"tracks": {"items": [{"uri": "spotify:track:q9", "name": "Green Lamp", "artists": [{"name": "Oak"}]}]}}
        if "recently-played" in path:
            return {"items": [{"played_at": "2026-12-20T10:00:00Z", "track": {"name": "A", "artists": [{"name": "X"}]}},
                              {"played_at": "2026-12-20T11:00:00Z", "track": {"name": "B", "artists": [{"name": "Y"}]}}]}
        return None

    async def _with_device(self, method, path, **kw):
        self.calls.append((method, path, None))

    def _is_known(self, item):
        return False


def run(c):
    return asyncio.run(c)


def test_play_next_queues_by_name_or_the_current_song():
    f = Fake()
    assert run(f.play_next("green lamp")) == "Queued."
    assert ("POST", "/me/player/queue?uri=spotify:track:q9", None) in f.calls
    assert run(Fake().play_next("")) == "Queued."


def test_liking_the_song_on_and_the_old_link_is_explained():
    f = Fake()
    assert run(f.like_current()) == "Liked."
    assert ("PUT", "/me/library?uris=spotify:track:t1", None) in [(m, p, None) for m, p, _ in f.calls]

    class Old(Fake):
        async def _api(self, method, path, **kw):
            self.last_error = "403 Insufficient client scope"
            raise SpotifyError("Spotify wouldn't do that just now. Try again in a moment?")
    try:
        run(Old().like_current())
        assert False
    except SpotifyError as e:
        assert "fresh Spotify link" in str(e)


def test_what_was_played_and_how_it_is_said():
    songs = run(Fake().listened())
    assert [s["name"] for s in songs] == ["A", "B"]
    now = datetime(2026, 12, 21, 9, 0)
    start, end, name = listening_days.span("yesterday", now)
    assert name == "yesterday" and end - start == 86400
    assert listening_days.sentence(songs, "yesterday") == "Yesterday you played A by X and B by Y."
    assert "last 50" in listening_days.sentence([], "yesterday")
