"""Is the Mac itself playing a video? (Plan A follow-up, Dec 2026.)

Buddy told a video from people talking only by how the room sounded (talk that never stops for a minute). The Mac
knows better: a playing video keeps the screen awake, and says so (`pmset -g assertions`, which needs no permission).
Chrome calls it "Video Wake Lock", Safari "WebKit Media Playback", players like IINA and VLC "... is playing".
Apps that keep the screen awake for other reasons (Amphetamine, caffeinate) are ignored by name.

While a video plays on the Mac, Buddy is careful (strict), exactly as when the room sounds like the TV.
"""
from __future__ import annotations

import asyncio
import re
import sys

_DISPLAY = re.compile(r"(PreventUserIdleDisplaySleep|NoDisplaySleepAssertion)\s+named:\s*\"([^\"]*)\"", re.I)
_VIDEO = re.compile(r"video|media playback|is playing|playing video|now playing|netflix|youtube|iina|vlc|quicktime|"
                    r"\btv\b|disney|prime video|iplayer|wake lock", re.I)
# Spotify and Apple Music play music, not a video (Dec 2026: "the Mac is playing a video (Spotify): being careful").
_NOT_VIDEO = re.compile(r"amphetamine|caffeinate|powerd|keepingyouawake|theine|lungo|zoom|teams|facetime|meet|"
                        r"spotify|apple ?music|\bmusic\b|tidal|deezer|soundcloud", re.I)


def video_in(assertions: str) -> str:
    """The name of what's playing a video, from `pmset -g assertions`, or "" if nothing is."""
    for line in (assertions or "").splitlines():
        m = _DISPLAY.search(line)
        if not m:
            continue
        who = line.split(":", 1)[0]  # "pid 123(Google Chrome)"
        name = m.group(2)
        if _NOT_VIDEO.search(who) or _NOT_VIDEO.search(name):
            continue
        if _VIDEO.search(name):
            app = re.search(r"\(([^)]+)\)", who)
            return app.group(1) if app else name
    return ""


# A call or meeting (Plan S 7b): the app holds the screen awake and says so by name. Only when it says call or meeting:
# a chat app that is simply open keeps the screen awake for other reasons.
_CALL_APP = re.compile(r"zoom|teams|facetime|webex|slack|meet|skype|discord", re.I)
_CALL_NAME = re.compile(r"\b(call|meeting|huddle|conference|video chat)\b", re.I)


def call_in(assertions: str) -> str:
    """The app holding a call or meeting on this Mac, from `pmset -g assertions`, or ""."""
    for line in (assertions or "").splitlines():
        m = _DISPLAY.search(line)
        who = line.split(":", 1)[0]
        if m and _CALL_APP.search(who) and _CALL_NAME.search(m.group(2)):
            app = re.search(r"\(([^)]+)\)", who)
            return app.group(1) if app else m.group(2)
    return ""


async def _assertions(runner=None) -> str:
    if runner is None and sys.platform != "darwin":
        return ""
    if runner is not None:
        code, out = await runner(["/usr/bin/pmset", "-g", "assertions"])
        return out if code == 0 else ""
    proc = await asyncio.create_subprocess_exec("/usr/bin/pmset", "-g", "assertions",
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
    except asyncio.TimeoutError:
        proc.kill()
        return ""
    return out.decode(errors="replace") if proc.returncode == 0 else ""


async def busy_with(runner=None) -> tuple[str, str]:
    """(the app playing a video, the app holding a call): one look at the Mac, either may be ""."""
    text = await _assertions(runner)
    return video_in(text), call_in(text)


async def playing(runner=None) -> str:
    """What's playing a video on this Mac right now ("" if nothing, or not a Mac)."""
    if runner is None and sys.platform != "darwin":
        return ""
    if runner is not None:
        code, out = await runner(["/usr/bin/pmset", "-g", "assertions"])
        return video_in(out) if code == 0 else ""
    proc = await asyncio.create_subprocess_exec("/usr/bin/pmset", "-g", "assertions",
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
    except asyncio.TimeoutError:
        proc.kill()
        return ""
    return video_in(out.decode(errors="replace")) if proc.returncode == 0 else ""
