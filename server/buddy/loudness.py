"""Buddy's volume goes 0-10: everything it plays, voice and music alike, follows it. The desk unit does the turning."""
from __future__ import annotations

MAX = 10


def clamp(level) -> int:
    return max(0, min(MAX, int(level)))
