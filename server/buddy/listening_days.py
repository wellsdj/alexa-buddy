"""Plan S 7a: "what did we listen to yesterday": which day is meant, and one spoken sentence about the songs."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta


def span(when: str, now: datetime) -> tuple[float, float, str]:
    """(from, until, the day in words) for "yesterday", "today" or "this week" (the default is today and yesterday)."""
    w = (when or "").lower()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if "yesterday" in w:
        return (midnight - timedelta(days=1)).timestamp(), midnight.timestamp(), "yesterday"
    if "week" in w:
        return (midnight - timedelta(days=7)).timestamp(), 0.0, "this week"
    if "today" in w or "tonight" in w or "morning" in w:
        return midnight.timestamp(), 0.0, "today"
    return (midnight - timedelta(days=1)).timestamp(), 0.0, "lately"


def sentence(songs: list[dict], day: str) -> str:
    """The top few songs and artists, said naturally. Spotify keeps only the last 50 plays, so older days may be empty."""
    if not songs:
        return (f"I can't see anything you played {day}. Spotify only remembers your last 50 songs, so it may be "
                "further back than that.")
    names = list(dict.fromkeys(f"{s['name']} by {s['artist']}" if s["artist"] else s["name"] for s in songs))
    artists = [a for a, _ in Counter(s["artist"].split(",")[0] for s in songs if s["artist"]).most_common(2)]
    head = ", ".join(names[:3][:-1]) + " and " + names[:3][-1] if len(names) > 1 else names[0]
    more = f" You mostly had {' and '.join(artists)} on." if len(songs) >= 6 and artists else ""
    return f"{day.capitalize()} you played {head}.{more}"
