"""Fills the music folder with free, legal tracks from the Internet Archive's netlabels.

These are albums the artists released under Creative Commons licences, so anyone may download and play them. Chart
songs aren't there: those need buying (iTunes, Bandcamp, Amazon) or copying from CDs. Each track is saved as
<music folder>/<Style>/<Artist> - <Title>.mp3, so the style becomes a playlist, and "Where these came from.txt"
keeps the credit and licence for each one.
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import urllib.parse
from pathlib import Path

import httpx

log = logging.getLogger("buddy.music")

SEARCH = "https://archive.org/advancedsearch.php"
META = "https://archive.org/metadata/"
FILES = "https://archive.org/download/"
PER_ALBUM = 4  # a few from each, so it's a mix
MOST = 200  # tracks in one go
MIN_S, MAX_S = 60, 600  # skip jingles and hour-long mixes
MAX_BYTES = 40 * 1024 * 1024
KEEP_FREE = 10 * 1024 ** 3  # always leave this much space on the Mac
CREDITS = "Where these came from.txt"


def safe(name: str, most: int = 80) -> str:
    """A name that's fine as a file name: no slashes, no leading dots."""
    return " ".join(re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", str(name)).split()).strip(". ")[:most].strip()


def seconds(length) -> float:
    """"08:05" or "485.2" -> seconds."""
    try:
        total = 0.0
        for part in str(length).split(":"):
            total = total * 60 + float(part)
        return total
    except ValueError:
        return 0.0


def first(v) -> str:
    return str((v[0] if v else "") if isinstance(v, list) else (v or ""))


def pick(meta: dict) -> list[dict]:
    """The tracks worth having from one album: proper mp3s of song length, one copy of each."""
    info = meta.get("metadata") or {}
    if "creativecommons.org" not in first(info.get("licenseurl")):
        return []
    out, seen = [], set()
    for f in meta.get("files") or []:
        name = str(f.get("name") or "")
        title = safe(first(f.get("title")))
        if f.get("format") not in ("VBR MP3", "MP3", "320Kbps MP3", "256Kbps MP3", "192Kbps MP3", "128Kbps MP3"):
            continue
        size = int(f.get("size") or 0)
        if not name.lower().endswith(".mp3") or not title or title.lower() in seen:
            continue
        if not MIN_S <= seconds(f.get("length")) <= MAX_S or not 0 < size <= MAX_BYTES:
            continue
        seen.add(title.lower())
        out.append({"file": name, "title": title, "size": size,
                    "artist": safe(first(f.get("artist") or f.get("creator") or info.get("creator"))) or "Unknown"})
    return out[:PER_ALBUM]


class FreeMusic:
    def __init__(self, library, client: httpx.AsyncClient | None = None):
        self.library = library
        self.client = client
        self.task: asyncio.Task | None = None
        self.style, self.want, self.got, self.error = "", 0, 0, ""

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()

    def status(self) -> dict:
        return {"busy": self.busy, "style": self.style, "want": self.want, "got": self.got, "error": self.error}

    def start(self, style: str, count: int = 25) -> str:
        """Start fetching in the background. Returns what to say."""
        style = safe(re.sub(r"[^\w\s&-]", " ", style or ""), 40).lower()
        style = re.sub(r"\b(some|free|music|songs|tracks)\b", " ", style)
        style = " ".join(style.split())
        if not style:
            return "What style would you like? Say something like lofi, house or jazz."
        if self.busy:
            return f"I'm still downloading the {self.style}: {self.got} of {self.want} so far."
        self.style, self.want, self.got, self.error = style, max(1, min(MOST, int(count or 25))), 0, ""
        self.task = asyncio.create_task(self._run())
        return (f"Okay, I'm downloading {self.want} free {style} tracks. Say play {style} in a minute or two.")

    def stop(self) -> None:
        if self.task:
            self.task.cancel()

    async def _run(self) -> None:
        client = self.client or httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=True)
        try:
            await self._fetch(client)
            if not self.got and not self.error:
                self.error = f"nothing found for {self.style}"
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("free music: %s", e)
            self.error = f"{type(e).__name__}: {e}"[:200]
        finally:
            if client is not self.client:
                await client.aclose()
            if self.got:
                await asyncio.to_thread(self.library.scan)
            log.info("free music: %d of %d %s tracks %s", self.got, self.want, self.style, self.error)

    async def _fetch(self, client: httpx.AsyncClient) -> None:
        folder: Path = self.library.folder / safe(self.style.title())
        folder.mkdir(parents=True, exist_ok=True)
        squashed = self.style.replace("-", "").replace(" ", "")
        names = dict.fromkeys((self.style, squashed, "lo-fi" if squashed == "lofi" else self.style))
        subject = " OR ".join(f'subject:("{n}")' for n in names)
        r = await client.get(SEARCH, params={
            "q": f"mediatype:audio AND collection:netlabels AND licenseurl:*creativecommons* AND ({subject})",
            "fl[]": "identifier", "sort[]": "downloads desc", "rows": max(30, self.want), "output": "json"})
        r.raise_for_status()
        for doc in r.json()["response"]["docs"]:
            album = urllib.parse.quote(str(doc["identifier"]), safe="")
            try:
                r = await client.get(META + album)
                r.raise_for_status()
                meta = r.json()
            except (httpx.HTTPError, ValueError):
                continue
            for t in pick(meta):
                if self.got >= self.want:
                    return
                if shutil.disk_usage(folder).free < KEEP_FREE + t["size"]:
                    self.error = "stopped: this Mac is nearly full"
                    return
                dest = folder / f"{safe(t['artist'] + ' - ' + t['title'], 150)}.mp3"
                if dest.exists():
                    continue
                if await self._save(client, f"{FILES}{album}/{urllib.parse.quote(t['file'])}", dest):
                    self.got += 1
                    with (folder / CREDITS).open("a", encoding="utf-8") as f:
                        f.write(f"{dest.name}\n  https://archive.org/details/{album}\n"
                                f"  licence: {first(meta['metadata'].get('licenseurl'))}\n")

    async def _save(self, client: httpx.AsyncClient, url: str, dest: Path) -> bool:
        part = dest.with_suffix(".part")  # only a finished download gets its real name
        try:
            size = 0
            async with client.stream("GET", url) as r:
                r.raise_for_status()
                with part.open("wb") as f:
                    async for chunk in r.aiter_bytes(65536):
                        size += len(chunk)
                        if size > MAX_BYTES:
                            return False
                        f.write(chunk)
            if not size:
                return False
            part.replace(dest)
            return True
        except (httpx.HTTPError, OSError) as e:
            log.info("free music: skipped %s: %s", dest.name, e)
            return False
        finally:
            part.unlink(missing_ok=True)
