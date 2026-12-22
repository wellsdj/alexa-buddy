"""Quieter at night, and gently back in the morning. When the night starts Buddy lowers its own volume to a sleeping-house
level. It used to jump straight back to the daytime volume when the night ended, so on 22 Dec 2026 the 7:01 reminder
shouted. Now it comes back one step every half hour. Change the volume yourself in between and that is respected."""
from __future__ import annotations

STEP_MIN = 30


def is_night(hour: int, start: int, end: int) -> bool:
    """On the 24-hour clock; the same number twice means "never"."""
    if start == end:
        return False
    return start <= hour or hour < end if start > end else start <= hour < end


def plan(hour: int, volume: int, saved: int, level: int, start: int, end: int, minute: int = 0) -> tuple[int, int]:
    """(the volume to use, the daytime volume kept until it's back there, or -1). level < 0 switches the idea off."""
    if level < 0:
        return volume, -1
    if is_night(hour, start, end):
        if saved < 0 and volume > level:
            return level, volume  # night has begun: keep the day's volume, go quiet
        return volume, saved
    if saved < 0:
        return volume, -1
    steps = ((hour - end) % 24 * 60 + minute) // STEP_MIN
    now, before = min(saved, level + steps), min(saved, level + max(0, steps - 1))
    if volume not in (now, before) and not (volume == level and steps):  # (level: Buddy was off for a while)
        return volume, -1  # you've changed it since
    return (now, -1) if now >= saved else (now, saved)
