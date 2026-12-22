"""Music through Buddy's own speaker (the radio), from a folder of tracks on this computer.

Dec 2026: this replaced Spotify. Put songs in the music folder ("Buddy Music" in your home folder) and Buddy can
play them by name, artist, album, style or playlist, with no account and no internet:
  - each folder inside it is a playlist ("play my gym playlist"), and so is a .m3u playlist file
  - playlists and albums play in order (by file name, "01 - Artist - Title.mp3"; or as listed in the .m3u) unless
    they ask for shuffle
  - titles and artists come from the file's own tags, else from a name like "Artist - Title.mp3"
Tracks are decoded here on the Mac and streamed to the desk unit exactly as the Spotify sound was, so the board's
software didn't change. Music waits by itself while Buddy listens, talks or rings, and carries on after.
free_music.py can fill the folder with free, legal tracks.
"""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
import random
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

from .config import Settings

log = logging.getLogger("buddy.music")

AUDIO = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".aif", ".aiff", ".ogg", ".oga", ".opus", ".wma", ".webm", ".mp4"}
LISTS = {".m3u", ".m3u8"}
MAX_TRACKS = 20000
AHEAD_S = 1.2  # how far ahead of the board to keep (it holds 1.5 s of music; more rides out weak Wi-Fi)
DUCK = 0.10  # while you're talking to Buddy the music sits at 10% (spotify_speaker.DUCK_TO is the same number)
WAKE_HOLD_S = 1.5  # a wake ducks the music at once, before the board even reports "listening"; this long if nothing follows
FADE_STEP = 0.5  # of full level per piece sent: down (or up) in two pieces, a fifth of a second
SETTLE_S = 0.7  # Buddy must have been quiet this long before music starts again (it dips to idle between steps)
CHUNK = 3200
GENERIC = {"music", "some music", "something", "anything", "a song", "some songs", "songs", "tunes", "some tunes",
           "something good", "my music", "my songs", "my favourites", "my favorites", "something nice", "a tune",
           "everything", "all my music", "all my songs", "shuffle", "a mix", "some bangers", "bangers",
           "music i love", "the music i love", "something i love", "my favourite music", "my favorite music"}
_FILLER = re.compile(r"^(?:(?:me|us|some|a bit of|a little|a few|my|the|songs? by|music by|anything by|something by|"
                     r"album|playlist)\s+)+|\s+(?:playlist|album|music|songs|tunes|please)$")


# Background folders: a different one first each time ("play it in order" puts them back).
MIXED = {"jazz", "piano", "more piano", "lofi", "ambience", "ambient", "background", "favourites", "favorites"}
# Folders whose sound goes round and round for three hours, then fades away (to fall asleep to).
NOISE = re.compile(r"\b(white|brown|pink) noise\b|\brain sounds?\b", re.I)
NOISE_FOR_S = 3 * 3600
FADE_S = 120
# A folder named for a style gives its songs that style when the file doesn't say.
STYLES = ("jazz", "piano", "classical", "lofi", "ambient", "rock", "pop", "house", "techno", "hip hop", "rap",
          "soul", "funk", "blues", "country", "folk", "reggae", "metal", "white noise")


class MusicError(Exception):
    """Something to say out loud instead of playing."""


@dataclass
class Track:
    path: str
    title: str
    artist: str = ""
    album: str = ""
    genre: str = ""
    playlists: list[str] = field(default_factory=list)
    mtime: float = 0.0

    def spoken(self) -> str:
        return f"{self.title} by {self.artist}" if self.artist else self.title


def norm(s: str) -> str:
    s = (s or "").lower().replace("&", " and ").replace("'", "").replace("’", "")
    return " ".join(re.findall(r"\w+", s))


def in_order(path: Path) -> list:
    """For sorting by name the way people number things: "2 - x" before "10 - y"."""
    return [[(0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.split(r"(\d+)", part.lower()) if x]
            for part in path.parts]


def from_name(path: Path) -> tuple[str, str]:
    """"03 - Daft Punk - One More Time.mp3" -> (title, artist)."""
    stem = re.sub(r"^\d{1,3}\s*[-._)]\s*|^\d{2}\s+(?=\D)", "", path.stem.replace("_", " ")).strip() or path.stem
    artist, dash, title = stem.partition(" - ")
    return (title.strip(), artist.strip()) if dash and title.strip() else (stem, "")


def read_tags(path: Path) -> Track:
    """Title and artist from the file. Raises if it isn't sound Buddy can open (e.g. a locked download)."""
    import av
    with av.open(str(path)) as f:
        if not f.streams.audio or f.streams.audio[0].codec_context is None:
            raise ValueError("no sound in it that can be opened")
        tags = {k.lower(): str(v).strip() for k, v in {**f.streams.audio[0].metadata, **f.metadata}.items()}
    title, artist = from_name(path)
    if tags.get("title"):
        title, artist = tags["title"], tags.get("artist") or artist
    else:
        artist = tags.get("artist") or artist
    return Track(str(path), title, artist, tags.get("album", ""), tags.get("genre", ""))


class Library:
    """The music folder, and finding things in it by how they were said."""
    listed: dict[str, list[str]] = {}  # .m3u playlists: the files in the order they're listed

    def __init__(self, settings: Settings):
        self.settings = settings
        self.index = settings.data_dir / "music_index.json"
        self.tracks: list[Track] = []
        self.bad: dict[str, float] = {}  # files that won't open -> when they were changed
        self.scanned_at = 0.0

    @property
    def folder(self) -> Path:
        chosen = (self.settings["music_folder"] or "").strip()
        return Path(chosen).expanduser() if chosen else Path.home() / "Buddy Music"

    def scan(self) -> int:
        """Look through the folder. Only new or changed files are opened, so this is quick after the first time."""
        folder = self.folder
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise MusicError("I can't open the music folder. Have a look at it in Controls, under Music.") from e
        known = {t.path: t for t in self.tracks} or self._load()
        tracks, lists, bad = [], [], {}
        for p in sorted(folder.rglob("*"), key=in_order):
            if p.name.startswith(".") or len(tracks) >= MAX_TRACKS:
                continue
            ext = p.suffix.lower()
            if ext in LISTS:
                lists.append(p)
            if ext not in AUDIO:
                continue
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            t = known.get(str(p))
            if t is None or t.mtime != mtime:
                if self.bad.get(str(p)) == mtime:
                    bad[str(p)] = mtime
                    continue
                try:
                    t = read_tags(p)
                except Exception as e:  # noqa: BLE001 - one broken file mustn't hide the rest
                    log.info("music: can't open %s: %s", p.name, e)
                    bad[str(p)] = mtime
                    continue
                t.mtime = mtime
            t.playlists = list(p.relative_to(folder).parts[:-1])
            if not t.genre:
                t.genre = next((s for s in STYLES for name in t.playlists if s in norm(name)), "")
            tracks.append(t)
        self.listed = self._read_lists(lists, tracks)
        self.tracks, self.bad, self.scanned_at = tracks, bad, time.monotonic()
        try:
            self.index.write_text(json.dumps([asdict(t) for t in tracks]))
        except OSError:
            pass
        return len(tracks)

    def _load(self) -> dict[str, Track]:
        try:
            return {d["path"]: Track(**d) for d in json.loads(self.index.read_text())}
        except (OSError, ValueError, TypeError, KeyError):
            return {}

    @staticmethod
    def _read_lists(lists: list[Path], tracks: list[Track]) -> dict[str, list[str]]:
        """.m3u playlists. Files are matched by name, so a playlist made on another computer still works."""
        by_file = {Path(t.path).name.lower(): t for t in tracks}
        by_stem = {norm(Path(t.path).stem): t for t in tracks} | {norm(f"{t.artist} {t.title}"): t for t in tracks}
        listed: dict[str, list[str]] = {}
        for p in lists:
            try:
                lines = p.read_text(encoding="utf-8-sig", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                line = line.strip()
                if line.upper().startswith("#EXTINF:"):
                    t = by_stem.get(norm(line.partition(",")[2]))
                elif line and not line.startswith("#"):
                    name = re.split(r"[\\/]", line)[-1]
                    t = by_file.get(name.lower()) or by_stem.get(norm(Path(name).stem))
                else:
                    continue
                if t and p.stem not in t.playlists:
                    t.playlists.append(p.stem)
                    listed.setdefault(p.stem, []).append(t.path)
        return listed

    def playlists(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for t in self.tracks:
            for name in t.playlists:
                out[name] = out.get(name, 0) + 1
        return out

    def summary(self) -> str:
        """What's there, for Claude to choose from ("something chill for studying")."""
        def top(values, n):
            counts: dict[str, int] = {}
            for v in values:
                if v:
                    counts[v] = counts.get(v, 0) + 1
            return ", ".join(f"{k} ({c})" for k, c in sorted(counts.items(), key=lambda x: -x[1])[:n]) or "none"
        return (f"{len(self.tracks)} tracks. Playlists: {top((p for t in self.tracks for p in t.playlists), 30)}. "
                f"Artists: {top((t.artist for t in self.tracks), 40)}. Styles: {top((t.genre for t in self.tracks), 20)}.")

    def find(self, query: str, kind: str = "") -> tuple[str, str, list[Track]] | None:
        """(what it matched, its name, the tracks). The whole name wins, then all the words, then nearly right
        (Buddy may have misheard a letter or two)."""
        q = norm(query)
        short = norm(_FILLER.sub("", q)) or q
        song, by, artist = short.rpartition(" by ")
        if by and kind in ("", "track"):
            hits = [t for t in self.tracks if _close(song, norm(t.title)) and _close(artist, norm(t.artist))]
            if hits:
                return "track", hits[0].title, hits[:1]
        groups: list[tuple[str, dict[str, list[Track]]]] = []
        for k, names in (("playlist", lambda t: t.playlists), ("artist", lambda t: [t.artist]),
                         ("track", lambda t: [t.title]), ("album", lambda t: [t.album]),
                         ("style", lambda t: [t.genre])):
            if kind in ("track", "artist", "album", "playlist") and k != kind and not (
                    kind == "playlist" and k == "style"):
                continue
            g: dict[str, list[Track]] = {}
            for t in self.tracks:
                for name in names(t):
                    if norm(name):
                        g.setdefault(name, []).append(t)
            groups.append((k, g))

        def hit(k, name, tracks):
            if k == "playlist" and name in self.listed:
                at = {path: i for i, path in enumerate(self.listed[name])}
                tracks = sorted(tracks, key=lambda t: at.get(t.path, len(at)))
            return k, name, tracks[:1] if k == "track" else tracks
        for want in dict.fromkeys((q, short)):
            for k, g in groups:
                for name, tracks in g.items():
                    if norm(name) == want:
                        return hit(k, name, tracks)
        words = set(short.split())
        if words:
            for k, g in groups:
                for name, tracks in sorted(g.items(), key=lambda x: len(x[0])):
                    if words <= set(norm(name).split()):
                        return hit(k, name, tracks)
            # "bohemian rhapsody queen": the words spread over the title and the artist
            for t in self.tracks:
                if len(words) > 1 and words <= set(norm(f"{t.title} {t.artist}").split()):
                    return "track", t.title, [t]
        best = (0.0, None)
        for k, g in groups:
            for name, tracks in g.items():
                r = difflib.SequenceMatcher(None, short, norm(name)).ratio()
                if r > best[0]:
                    best = (r, hit(k, name, tracks))
        return best[1] if best[0] >= 0.8 else None


def _close(a: str, b: str) -> bool:
    return bool(a and b) and (a == b or set(a.split()) <= set(b.split())
                              or difflib.SequenceMatcher(None, a, b).ratio() >= 0.8)


class Decoder:
    """One track as mono 16-bit sound at the board's rate, evened out so quiet and loud songs match."""

    def __init__(self, path: str, rate: int, start_s: float = 0.0):
        import av
        web = path.startswith(("http://", "https://"))
        # a web address may only lead to more of the web, never to a file on this Mac
        self.file = av.open(path, options={"protocol_whitelist": "http,https,tcp,tls,crypto"} if web else {},
                            timeout=15 if web else None)
        self.stream = self.file.streams.audio[0]
        if start_s > 0.5:
            try:
                self.file.seek(int(start_s * 1_000_000))  # in millionths of a second
            except av.error.FFmpegError:
                if not web:  # a live stream can't be wound on: carry on from now
                    raise
        self.frames = self.file.decode(self.stream)
        g = self.graph = av.filter.Graph()
        g.link_nodes(g.add_abuffer(template=self.stream), g.add("loudnorm", "I=-16:TP=-1.5:LRA=11"),
                     g.add("aresample", str(rate)), g.add("aformat", f"sample_fmts=s16:channel_layouts=mono:"
                                                                     f"sample_rates={rate}"),
                     g.add("abuffersink")).configure()
        self.ended = False
        self._using = threading.Lock()  # closing the file while another thread is reading it crashes the whole of Buddy
        self._closed = False

    def read(self) -> bytes:
        """The next bit (about a tenth of a second or more), or b"" at the end (or once it's closed)."""
        with self._using:
            return b"" if self._closed else self._read()

    def _read(self) -> bytes:
        import av
        out: list[np.ndarray] = []
        got = 0
        while got < CHUNK:
            try:
                f = self.graph.pull()
                out.append(f.to_ndarray().reshape(-1))
                got += out[-1].size
                continue
            except (BlockingIOError, EOFError, av.error.EOFError):
                if self.ended:
                    break
            frame = None
            while frame is None:
                try:
                    frame = next(self.frames)
                except StopIteration:
                    break
                except av.error.InvalidDataError:
                    continue  # a damaged bit in the middle: skip it
            if frame is None:
                self.ended = True
            self.graph.push(frame)  # None = that's all: lets the last bit out
        return np.concatenate(out).astype("<i2").tobytes() if out else b""

    def close(self) -> None:
        """Never waits: if a read is going on, a helper closes the file as soon as that's done."""
        self._closed = True
        if self._using.acquire(blocking=False):
            try:
                self.file.close()
            finally:
                self._using.release()
        else:
            threading.Thread(target=self._close_after, name="music-close", daemon=True).start()

    def _close_after(self) -> None:
        with self._using:
            self.file.close()


class MusicPlayer:
    """Plays a queue of tracks on the desk unit(s)."""

    def __init__(self, settings: Settings, hub):
        from .nowplaying import NowPlaying
        self.state = NowPlaying()  # the one record of what's playing (nowplaying.py): everything asks it
        self._ran_out = False  # the queue finished by itself
        self.settings = settings
        self.hub = hub
        self.library = Library(settings)
        self.queue: list[Track] = []
        self.ordered: list[Track] = []  # the same tracks before shuffling, for "turn shuffle off"
        self.at = 0  # where in the queue
        self.pos = 0.0  # seconds into the track
        self._paused = True
        self.playing = False  # sound is coming out right now
        self.error = ""
        self.rate = 0
        self.bytes_out = 0
        self.task: asyncio.Task | None = None
        self.loop, self._stream, self.ends_at = "", None, 0.0
        self._gain = 0.0  # where the fade has got to (0 = silent, 1 = the music's own volume)
        self._want = 1.0
        self._jump = False  # skipped or changed: drop what's being decoded
        self._scanning = asyncio.Lock()
        self._idle_since: float | None = None
        from .free_music import FreeMusic
        self.free = FreeMusic(self.library)
        from .spotify_speaker import SpotifySpeaker
        self.spotify = SpotifySpeaker(settings, hub, self)  # Spotify: the Mac's Spotify app, its sound on the radio
        from .spotify import Spotify
        self.spotify.control = Spotify(settings)  # and Spotify's controls, once signed in ("play my jazz playlist")
        self.spotify.control.speaker = self.spotify

    # ---------- starting up ----------
    async def start(self) -> None:
        self.task = asyncio.create_task(self._pump())
        await self.spotify.start()
        self.spotify.control.refresh_taste_soon()  # their top artists and liked songs, so Buddy knows their music
        try:
            n = await self.scan()
            log.info("music: %d tracks in %s", n, self.library.folder)
        except MusicError as e:
            self.error = str(e)

    async def stop(self) -> None:
        self.free.stop()
        await self.spotify.stop()
        if self.task:
            self.task.cancel()
            self.task = None

    async def scan(self, if_older_s: float = 0.0) -> int:
        async with self._scanning:
            if not self.library.scanned_at or time.monotonic() - self.library.scanned_at > if_older_s:
                await asyncio.to_thread(self.library.scan)
            return len(self.library.tracks)

    @property
    def now(self) -> Track | None:
        return self.queue[self.at] if self.at < len(self.queue) else None

    @property
    def paused(self) -> bool:
        return self._paused

    @paused.setter
    def paused(self, value: bool) -> None:
        self._paused = bool(value)
        self._sync()

    def _sync(self) -> None:
        """Tell the record what the folder player is doing (call after the queue or its place in it changes)."""
        self.state.folder(self.now, self.folder_active)

    @property
    def last_source(self) -> str:
        """"spotify" or "folder": what "carry on" means."""
        return "folder" if self.state.source == "radio" else self.state.source

    @last_source.setter
    def last_source(self, value: str) -> None:
        self.state.source = value

    @property
    def folder_active(self) -> bool:
        """The music folder is on (even if it's waiting while Buddy talks)."""
        return not self._paused and self.now is not None

    @property
    def active(self) -> bool:
        """Music is on: the folder, or Spotify (the Mac's app, through the radio). Asked of the one record."""
        return self.state.on

    @property
    def stoppable(self) -> bool:
        """On, or asked for a moment ago and about to be: what "stop" and "off" act on."""
        return self.active or bool(getattr(self.spotify, "starting", False))

    def status(self) -> dict:
        lib = self.library
        return {"folder": str(lib.folder), "tracks": len(lib.tracks), "playlists": lib.playlists(),
                "cant_open": [Path(p).name for p in list(lib.bad)[:10]], "cant_open_count": len(lib.bad),
                "playing": self.playing, "now": self.now.spoken() if self.folder_active else "", "error": self.error,
                "rate": self.rate, "kb_out": self.bytes_out // 1024, "free": self.free.status(),
                "spotify": self.spotify.status()}

    # ---------- what Buddy can do (each returns what to say; "" = the music says it) ----------
    async def play(self, query: str = "", kind: str = "", shuffle: bool = False) -> str:
        query = (query or "").strip()
        if not query and self.now is not None:
            self.paused = False
            return ""
        n = await self.scan(if_older_s=5)
        if not n:
            locked = f" There are {len(self.library.bad)} files there, but they're locked or damaged." \
                if self.library.bad else ""
            return ("My music folder's empty, so there's nothing to play yet." + locked + " Put some songs in "
                    f"{self.library.folder.name} on the Mac, or ask me to download some free music.")
        if not any(x.role == "device" for x in self.hub.sessions.values()):
            return "My speaker's switched off at the moment, so I can't play music."
        if re.search(r"\bfavou?rites?\b|\bsongs? i (like|love)d?\b", query, re.I):
            loved = [t for t in self.library.tracks if t.path in self.favourites()]
            if loved:
                self._set(random.sample(loved, len(loved)), loved)
                return "Playing your favourites."
        if not query or norm(query) in GENERIC:
            self._set(random.sample(self.library.tracks, n))
            return "Here's a mix of your music."
        found = self.library.find(query, kind)
        if not found:  # the ears are often a letter or two out ("ethic" for Epic): try the folder names
            names = {norm(p): p for p in self.library.playlists()}
            near = difflib.get_close_matches(norm(query), list(names), n=1, cutoff=0.6)
            if near:
                found = self.library.find(names[near[0]], "playlist")
        if not found:
            return f"I couldn't find {query} in your music folder."
        what, name, tracks = found
        if NOISE.search(name) or NOISE.search(query):
            self._set(tracks)
            self.loop, self.ends_at = "all", time.monotonic() + NOISE_FOR_S
            return f"Playing {name} for three hours, then it'll fade out."
        if what == "track":
            # the song asked for, then carry on with the rest, mixed up
            rest = [t for t in self.library.tracks if t.path != tracks[0].path]
            self._set(tracks + random.sample(rest, len(rest)))
            return f"Playing {tracks[0].spoken()}."
        if shuffle or what not in ("playlist", "album") or norm(name) in MIXED:  # an artist or a style has no order of its own
            self._set(random.sample(tracks, len(tracks)), tracks)
            return f"Shuffling {name}." if shuffle else f"Playing {name}."
        self._set(tracks)
        return f"Playing {name}."

    async def play_url(self, url: str, title: str) -> str:
        """A sound that's on the web (sci-fi mode), through Buddy's own speaker."""
        if not url.startswith(("http://", "https://")):
            return "error: that isn't a web address"
        if not any(x.role == "device" for x in self.hub.sessions.values()):
            return "error: the speaker is switched off"
        self._set([Track(url, title)])
        return f"Playing {title} on Buddy's speaker."

    async def shuffle(self, on: bool = True) -> str:
        """Mix up (or put back in order) what's still to come. The song that's on carries on."""
        now = self.now
        if now is None:
            return await self.play() if on else "Nothing's playing right now."
        if on:
            rest = self.queue[:self.at] + self.queue[self.at + 1:]
            self.queue, self.at = [now] + random.sample(rest, len(rest)), 0
            return "Shuffled."
        self.queue = list(self.ordered)
        self.at = self.queue.index(now)
        return "Back in order."

    def _set(self, tracks: list[Track], ordered: list[Track] | None = None) -> None:
        self.spotify.pause(by_user=False)  # the folder starting: Spotify stops, not both at once
        self.queue, self.at, self.pos, self.loop = list(tracks), 0, 0.0, ""
        self.ends_at = 0.0
        self.ordered = list(ordered or tracks)
        self.paused, self._jump, self.error = False, True, ""

    def pause(self) -> str:
        """"Off", "stop", "pause": the user's. It stays stopped until they ask for music again."""
        self.spotify.pause()  # (records the user's "off" in the record, and pauses the Spotify app if it was playing)
        self.paused = True
        return ""

    def heard(self) -> float:
        """Where in the song you've actually got to (what's been sent runs a bit ahead of what's been played)."""
        st = self._stream
        if not st:
            return self.pos
        return max(0.0, self.pos - max(0.0, st["sent"] / (st["rate"] * 2) - (time.monotonic() - st["from"])))

    def seek(self, seconds: float, absolute: bool = False) -> str:
        if self.now is None:
            return "Nothing's playing right now."
        self.pos = max(0.0, seconds if absolute else self.heard() + seconds)
        self.paused, self._jump = False, True
        return ""

    def repeat(self, what: str) -> str:
        """what: "song", "all" (the playlist round and round) or "" to stop looping."""
        if self.now is None:
            return "Nothing's playing right now."
        self.loop = what
        return {"song": "Looping this song.", "all": "Looping the whole lot."}.get(what, "Looping off.")

    def _finished(self) -> None:
        """The song ran out."""
        self.pos = 0.0
        if self.loop == "song":
            return
        self.at += 1
        if self.now is None and self.loop == "all":
            self.at = 0
        if self.now is None:
            self.paused, self._ran_out = True, True  # let the end of the last song play out
        else:
            self._sync()  # the next song

    def skip(self, back: bool = False, count: int = 1) -> str:
        if self.now is None:
            return "Nothing's playing right now."
        count = max(1, int(count or 1))
        self.at = max(0, self.at - count) if back else self.at + count
        if self.at >= len(self.queue) and self.loop == "all":
            self.at %= len(self.queue)
        if self.loop == "song":
            self.loop = ""
        self.pos, self._jump = 0.0, True
        if self.now is None:
            self.paused = True
            return "That was the last one."
        self.paused = False
        return ""

    def set_volume(self, percent: int) -> str:
        percent = max(0, min(100, int(percent)))
        self.settings.update({"music_volume": percent})
        return f"Music at {percent} percent."

    def favourites(self) -> list[str]:
        try:
            return list(json.loads((self.settings.data_dir / "favourites.json").read_text()))
        except (OSError, ValueError):
            return []

    def favourite(self, on: bool = True) -> str:
        """Keep (or drop) the song that's on."""
        if self.now is None:
            return "Play the song first, then tell me you love it."
        loved = [p for p in self.favourites() if p != self.now.path]
        if on:
            loved.append(self.now.path)
        (self.settings.data_dir / "favourites.json").write_text(json.dumps(loved))
        return f"Added {self.now.title} to your favourites." if on else f"Taken {self.now.title} out of your favourites."

    def fade(self) -> float:
        """1 normally; sliding to 0 over the last couple of minutes of a timed sound."""
        if not self.ends_at:
            return 1.0
        return max(0.0, min(1.0, (self.ends_at - time.monotonic()) / FADE_S))

    def now_playing(self) -> str:
        return self.state.describe()

    # ---------- sending it to the board ----------
    def _targets(self) -> list:
        """The desk units free to play music: everything waits while Buddy listens, talks, rings or is on a call."""
        devices = [s for s in self.hub.sessions.values() if s.role == "device"]
        calls = getattr(self.hub, "calls", None)
        free = [s for s in devices if _free(s, self._stream is not None)]
        if not free or getattr(calls, "current", None):
            self._idle_since = None
            return []
        now = time.monotonic()
        if self._idle_since is None:
            self._idle_since = now
        return free if now - self._idle_since >= SETTLE_S else []

    async def _pump(self) -> None:
        dec = stream = None
        misses = 0  # tracks in a row that wouldn't play
        while True:
            try:
                if self._jump and dec:
                    dec.close()
                    dec = None
                jumped, self._jump = self._jump, False
                if self.ends_at and time.monotonic() >= self.ends_at:  # faded right out: off
                    self.paused, self.ends_at = True, 0.0
                targets = self._targets() if self.folder_active else []
                if stream and (jumped or not targets or {s.id for s in stream["to"]} != {s.id for s in targets}):
                    # The board drops what it hadn't played yet: carry on from what was really heard.
                    if not jumped:
                        unheard = max(0.0, stream["sent"] / (stream["rate"] * 2) - (time.monotonic() - stream["from"]))
                        self.pos = max(0.0, self.pos - unheard)
                        if dec:
                            dec.close()
                            dec = None
                    await self._end(stream, drop=not self._ran_out)
                    stream, self._stream, self.playing = None, None, False
                if stream and targets and (_level(targets) != self._want or
                                          (_deep(targets) and stream["volume"] != self.settings["music_volume"])):
                    # Quieter (or louder) now, not in a second: start the sound again from what was really heard.
                    self.pos = self.heard()
                    if dec:
                        dec.close()
                        dec = None
                    stream = self._stream = await self._begin(targets)
                if not targets:
                    self.playing, self._gain = False, 0.0
                    await asyncio.sleep(0.1)
                    continue
                if stream is None:
                    stream = self._stream = await self._begin(targets)
                if dec is None:
                    dec = await asyncio.to_thread(Decoder, self.now.path, stream["rate"], self.pos)
                    log.info("music: playing %s", self.now.spoken())
                pcm = await asyncio.to_thread(dec.read)
                if self._jump or not self.folder_active:
                    continue
                if not pcm:  # the end: straight on to the next one
                    dec.close()
                    dec = None
                    self._finished()
                    continue
                misses = 0
                await self._send(stream, pcm)
            except asyncio.CancelledError:
                if dec:
                    dec.close()
                raise
            except Exception as e:  # noqa: BLE001 - one bad file (or a board that vanished) mustn't end the music
                log.warning("music: couldn't play %s: %s", self.now.title if self.now else "?", e)
                self.error = f"couldn't play {self.now.title if self.now else 'that'}: {e}"[:200]
                dec, self.pos, self.at, misses = None, 0.0, self.at + 1, misses + 1
                if self.now is None or misses >= 5:
                    self.paused = True
                await asyncio.sleep(0.2)

    async def _begin(self, sessions) -> dict:
        # Newer board software plays music at 32 kHz; older plays everything at 16 kHz.
        rate = 32000 if all(_fw(s) >= (1, 2) for s in sessions) else 16000
        seqs = {}
        for s in sessions:
            s.seq = (s.seq + 1) % 256
            seqs[s.id] = s.seq
            await s.send_json({"type": "audio_start", "seq": s.seq, "rate": rate, "text": "", "music": True})
        self.rate, self._want = rate, _level(sessions)
        self._ran_out = False
        return {"to": sessions, "seq": seqs, "from": time.monotonic(), "sent": 0, "rate": rate,
                "volume": self.settings["music_volume"]}

    async def _send(self, stream: dict, pcm: bytes) -> None:
        volume = int(self.settings["music_volume"])
        gain = (volume / 100) ** 2 * self.fade()  # squared: sounds like an even turn of the knob
        per_s = stream["rate"] * 2
        for i in range(0, len(pcm), CHUNK):
            played = time.monotonic() - stream["from"]
            ahead = stream["sent"] / per_s - played
            if ahead < 0:  # fell behind (a new file opening): the board had a gap, so count from now
                stream["from"] += -ahead
            # a board with a big reservoir is kept further ahead (built up gradually, not in one burst)
            most = min(DEEP_LEAD_S, 1.0 + played) if _deep(stream["to"]) else AHEAD_S
            if ahead > most:
                await asyncio.sleep(ahead - most)
            if self._jump or self.paused or not all(_free(s, True) for s in stream["to"]):
                return
            if _level(stream["to"]) != self._want:
                return  # they've started (or stopped) talking: change level now, not after this whole bit
            part = pcm[i:i + CHUNK]
            was, self._gain = self._gain, self._gain + max(-FADE_STEP, min(FADE_STEP, self._want - self._gain))
            if gain * was < 1 or gain * self._gain < 1:
                x = np.frombuffer(part, "<i2")
                part = (x * np.linspace(gain * was, gain * self._gain, len(x))).astype("<i2").tobytes()
            for s in stream["to"]:
                await s.send_audio(stream["seq"][s.id], part)
            stream["sent"] += len(part)
            self.bytes_out += len(part)
            self.pos += len(part) / per_s
            self.playing = True

    async def _end(self, stream: dict, drop: bool = False) -> None:
        for s in stream["to"]:
            if drop and deep_buffer(s):  # seconds are waiting on the board: pause means now
                await s.send_json({"type": "stop_audio", "seq": stream["seq"][s.id]})
            await s.send_json({"type": "audio_end", "seq": stream["seq"][s.id], "bytes": stream["sent"]})


def _free(s, playing: bool = False) -> bool:
    """Music can play: nothing going on, or only a quiet "was that for me?" check. Music that's already on also
    carries on (quieter) while they talk and Buddy thinks; it stops only for Buddy's own voice and alarms."""
    states = ("idle", "listening", "thinking") if playing else ("idle",)
    return (s.state in states or getattr(s, "quietly", False)) and not s.ringing


DEEP_LEAD_S = 4.0  # how far ahead of a desk unit with a big speaker reservoir we try to be


def deep_buffer(session) -> bool:
    """The desk unit says how much sound it can hold (1.8.13 on: 512 KB; older: 96 KB and says nothing)."""
    return int(session.info.get("spk_kb") or 0) >= 256


def _deep(sessions) -> bool:
    return all(deep_buffer(s) for s in sessions)


def _level(sessions) -> float:
    now = time.monotonic()
    talking = any((s.state in ("listening", "thinking") and not getattr(s, "quietly", False))
                  or now < getattr(s, "duck_until", 0.0) for s in sessions)
    return DUCK if talking else 1.0


def _fw(session) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in str(session.info.get("fw", "0")).split(".")[:2])
    except ValueError:
        return (0,)
