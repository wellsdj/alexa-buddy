"""Plan S: which song did they mean? "Play Space and Time" has many songs of that name: pick the one they are most likely to
want, from what is known about them (their top songs, liked songs, how often Buddy has played it, artists they listen to),
and when two are as likely as each other, ask which, instead of guessing."""
from __future__ import annotations

import json
import time
from pathlib import Path


class Plays:
    """How many times Buddy has played each song (Spotify doesn't give play counts, so Buddy keeps its own)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            self.counts: dict[str, int] = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.counts = {}
        self._last = ""

    def add(self, uri: str) -> None:
        if not uri or uri == self._last:
            return  # the same song confirmed again isn't another play
        self._last = uri
        self.counts[uri] = self.counts.get(uri, 0) + 1
        try:
            self.path.write_text(json.dumps(self.counts))
            self.path.chmod(0o600)
        except OSError:
            pass

    def count(self, uri: str) -> int:
        return self.counts.get(uri, 0)


def score(item: dict, ranks: dict, liked: set, plays: Plays | None, artists: set) -> float:
    """Higher = more likely what they want. Their own songs first, then songs by artists they listen to."""
    uri = item.get("uri", "")
    s = 0.0
    s += 50 * float(ranks.get(uri, 0.0))              # in their top songs (1.0 = the very top)
    s += 30 if uri in liked else 0                    # they liked it
    s += min(40, 10 * (plays.count(uri) if plays else 0))  # Buddy has played it for them before
    names = {"".join(c for c in (a.get("name") or "").lower() if c.isalnum()) for a in item.get("artists") or []}
    s += 15 if names & artists else 0                 # an artist they listen to
    s += float(item.get("popularity") or 0) / 10      # and, for the rest, what most people mean (0 to 10)
    return s


def choose(items: list[dict], ranks: dict, liked: set, plays: Plays | None, artists: set) -> tuple[dict | None, dict | None]:
    """(the song to play, a second song to ask about when it is a close call)."""
    ranked = sorted(items, key=lambda i: score(i, ranks, liked, plays, artists), reverse=True)
    if not ranked:
        return None, None
    if len(ranked) > 1:
        a, b = ranked[0], ranked[1]
        same_name = (a.get("name") or "").lower() == (b.get("name") or "").lower()
        close = score(a, ranks, liked, plays, artists) - score(b, ranks, liked, plays, artists) < 3.0
        different_artists = ({x.get("name") for x in a.get("artists") or []}
                             != {x.get("name") for x in b.get("artists") or []})
        known_a = score(a, ranks, liked, plays, artists) >= 15  # something they know: never ask about that
        if same_name and close and different_artists and not known_a:
            return a, b
    return ranked[0], None
