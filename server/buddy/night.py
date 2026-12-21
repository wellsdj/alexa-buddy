"""Plan S phase 7b: quieter at night. When the night starts Buddy lowers its own volume to a sleeping-house level, and when
the night ends it puts back what you had. If you change the volume yourself in between, that is respected: it is only put
back if it is still the night level."""
from __future__ import annotations


def is_night(hour: int, start: int, end: int) -> bool:
    """On the 24-hour clock; the same number twice means "never"."""
    if start == end:
        return False
    return start <= hour or hour < end if start > end else start <= hour < end


def plan(hour: int, volume: int, saved: int, level: int, start: int, end: int) -> tuple[int, int]:
    """(the volume to use, the daytime volume kept while it is night or -1). level < 0 switches the idea off."""
    if level < 0:
        return volume, -1
    if is_night(hour, start, end):
        if saved < 0 and volume > level:
            return level, volume  # night has begun: keep the day's volume, go quiet
        return volume, saved
    if saved >= 0:
        return (saved if volume == level else volume), -1  # morning: back to what you had, unless you've changed it since
    return volume, -1
