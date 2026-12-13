"""Sci-fi mode: hearing what's on a web page. A plain audio file or stream (a podcast, a radio station) plays on
Buddy's own speaker. Anything the site keeps inside its own player (YouTube) plays in the browser window instead, so
its sound comes from the Mac; nothing is ever saved or ripped."""
from __future__ import annotations

import asyncio
import logging
import re

log = logging.getLogger("buddy.online")

AUDIO_LINK = re.compile(r"^https?://[^\s\"'<>]+\.(mp3|m4a|aac|ogg|opus|wav|flac|m3u8)(\?[^\s\"'<>]*)?$", re.I)

TOOL = {"type": "function", "function": {
    "name": "play_audio", "description": "Let them hear what's on this page. n: the numbered play button or audio "
    "link to use (leave out to take whatever sound the page has). title: what it is, in a few words. Call finish "
    "afterwards.",
    "parameters": {"type": "object", "properties": {"n": {"type": "integer"}, "title": {"type": "string"}},
                   "required": []}}}

RULE = ("\n\nIf they want to HEAR something (a podcast, radio, a clip), go to it and use play_audio, then finish. "
        "Don't say it's playing unless play_audio said so.")

FIND_JS = """() => {
  const media = [...document.querySelectorAll('audio,video')];
  const src = m => m.currentSrc || m.src || (m.querySelector('source') || {}).src || '';
  const on = media.find(m => !m.paused && !m.ended);
  const list = media.map(src);
  document.querySelectorAll('a[href]').forEach(a => list.push(a.href));
  const og = document.querySelector('meta[property="og:audio"]');
  if (og) list.push(og.content);
  return {playing: !!on, src: on ? src(on) : '', list: list.filter(Boolean).slice(0, 400)};
}"""
START_JS = """() => { const m = document.querySelector('audio,video'); if (m && m.paused) m.play().catch(() => {}); }"""
PAUSE_JS = """() => document.querySelectorAll('audio,video').forEach(m => m.pause())"""


async def _each(page, script) -> list:
    """Run it in the page and in every frame inside it (players are often embedded)."""
    out = []
    for frame in page.frames:
        try:
            out.append(await frame.evaluate(script))
        except Exception:  # noqa: BLE001 - a frame that went away or won't be read
            pass
    return out


async def pause(page) -> None:
    if not page.is_closed():
        await _each(page, PAUSE_JS)


async def play(tab, music, n=None, title: str = "", wait_s: float = 2.0) -> tuple[str, bool]:
    """(what happened, is it playing in the page itself)."""
    title = (title or "").strip()[:80]
    url = ""
    if n is not None:
        item = tab.item(n)
        if item is None:
            return "No such number: look again.", False
        href = await tab._el(n).get_attribute("href")
        if href and AUDIO_LINK.match(href):
            url = href
        else:
            await tab.click(n)
            await asyncio.sleep(wait_s)
    found = await _each(tab.page, FIND_JS)
    if not url and not any(f["playing"] for f in found):
        await _each(tab.page, START_JS)
        await asyncio.sleep(wait_s)
        found = await _each(tab.page, FIND_JS)
    if not url:
        sounding = [f["src"] for f in found if f["playing"] and f["src"].startswith(("http://", "https://"))]
        inside = any(f["playing"] for f in found) and not sounding
        links = [] if inside else [u for f in found for u in f["list"] if AUDIO_LINK.match(u)]
        url = (sounding + links + [""])[0]
    if url and music is not None:
        said = await music.play_url(url, title or "that")
        if not said.startswith("error:"):
            await _each(tab.page, PAUSE_JS)  # once is enough
            return said, False
    if any(f["playing"] for f in found):
        return "It's playing in the browser window, so the sound comes from the Mac.", True
    return ("That didn't work: no sound found on this page. Click the play button or the episode, then "
            "play_audio again."), False
