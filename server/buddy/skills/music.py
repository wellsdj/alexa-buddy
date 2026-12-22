"""Music: the music folder (buddy/music.py), or Spotify through Buddy (the Mac's Spotify app, spotify_speaker.py and spotify.py)."""
from __future__ import annotations

import logging
import re

from .. import intents
from ..music import MusicError
from .. import banter
from .base import Reply, quick_failed

log = logging.getLogger("buddy.brain")


# "from my music folder", "my downloaded songs": the folder, not Spotify.
FOLDER_WORDS = re.compile(r"\s*\b(?:(?:from|in|on|off|out of) (?:my|the) (?:music )?(?:folder|files|mac|computer|downloads)|"
                          r"(?:my |the )?(?:music folder|downloaded (?:music|songs|tracks)))\b", re.I)


SPOTIFY_EXTRAS = ("play_next", "history", "by_lyrics", "favourite", "unfavourite")


class MusicSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "music", "description": "Music on Buddy's own speaker, from Spotify (their account: their playlists, "
                                            "liked songs and favourites; you know their taste from the prompt). action: "
                                            "play (query = a song, artist, album, one of their playlists, 'liked songs' or a "
                                            "mood or style; no query = a mix of their favourites; shuffle = true for a random "
                                            "order), shuffle and unshuffle, pause, resume, next, previous (count = how many "
                                            "songs), seek (seconds: forward, or negative to go back), loop (query = song, "
                                            "playlist or off), now_playing, playlists (their playlists). folder = true uses "
                                            "their music folder on the Mac instead, only when they say folder, files or "
                                            "downloaded: there list shows what's in it, download gets free, legal tracks of "
                                            "one style (query, count up to 200), favourite and unfavourite mark the song "
                                            "that's on. play_next (query = song, or none for the one on) queues it next; "
                                            "history (query = yesterday, today or this week) says what they listened to; "
                                            "by_lyrics (query = the words they remember) finds and plays the song; "
                                            "favourite and unfavourite also like and unlike on Spotify ('this song' always "
                                            "means the one playing now: never ask which). Never use this tool for the "
                                            "desk unit's alarm sounds: those are not songs. While music plays keep the "
                                            "reply to a few words. If Spotify isn't connected the folder is used anyway.",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["play", "shuffle", "unshuffle", "pause", "resume", "next", "previous", "now_playing",
                                                        "seek", "loop", "playlists", "favourite", "unfavourite", "similar", "list",
                                                        "download", "play_next", "history", "by_lyrics"]},
                "query": {"type": "string"}, "folder": {"type": "boolean"}, "spotify": {"type": "boolean"}, "seconds": {"type": "integer"}, "shuffle": {"type": "boolean"}, "count": {"type": "integer"}, "kind": {"type": "string", "enum": ["track", "artist", "album", "playlist"]}}, "required": ["action"]}}},
    ]

    def _music_off(self) -> None:
        if self.online is not None:
            self.online.hush()
        if self.music is not None and getattr(self.music, "stoppable", self.music.active):
            self.music.pause()

    async def _music(self, a: dict) -> str:
        """The music folder. Returns what to say ("" for pause and skip: the music says it all)."""
        mu = self.music
        if mu is None:
            return "My music isn't set up yet."
        try:
            act = a.get("action", "play")
            sp = getattr(mu, "spotify", None)
            raw = a.get("query") or ""
            query = re.sub(r"\s*\b(on|from|off|using|with) spotify\b", "", raw, flags=re.I).strip()
            asked = bool(a.get("spotify")) or query != raw.strip() or bool(re.search(r"\bspotify\b", raw, re.I))
            query = re.sub(r"\bspotify\b", "", query, flags=re.I).strip()
            plain = FOLDER_WORDS.sub("", query).strip()
            folder = bool(a.get("folder")) or plain != query
            # Dec 2026: music comes from Spotify now (once its controls are signed in); the folder when they say so.
            ctl = sp.control if sp is not None else None
            ready = sp is not None and sp.signed_in and ctl is not None and ctl.connected
            if act == "resume" and not asked and not folder:
                use = getattr(mu, "last_source", "") or self.settings.get("music_source", "spotify")
                asked, folder = use == "spotify" and ready, use == "folder"
            spotify = asked or (not folder and ready and self.settings.get("music_source", "spotify") == "spotify")
            if spotify and sp is not None and act in ("play", "resume", "playlists"):
                return await self._spotify(act, plain, a.get("kind", ""), shuffle=bool(a.get("shuffle")))
            # Spotify's, even when it's paused or between two songs ("nothing's playing" was wrong then)
            on_spotify = sp is not None and (sp.active or (getattr(mu, "last_source", "") == "spotify"
                                                            and not mu.folder_active))
            if on_spotify and ready and act in ("next", "previous", "shuffle", "unshuffle", "seek",
                                                                    "loop"):
                return await self._spotify_control(ctl, act, a)  # Spotify's on: these act on Spotify
            if sp is not None and sp.active and act in ("next", "previous"):
                return await self._spotify(act, "", "")
            if act in SPOTIFY_EXTRAS and ready and (sp.active or act not in ("favourite", "unfavourite")):
                return await self._spotify_extra(ctl, act, query)
            if sp is not None and sp.active and act in ("favourite", "unfavourite"):
                return "Like it in the Spotify app for now: I can't change your Spotify likes."
            mu.last_source = "folder" if act in ("play", "resume") else getattr(mu, "last_source", "")
            if act == "play":
                return await mu.play(plain, a.get("kind", ""), shuffle=bool(a.get("shuffle")))
            if act == "resume":
                return await mu.play()
            if act in ("shuffle", "unshuffle"):
                return await mu.shuffle(act == "shuffle")
            if act == "pause":
                if self.online is not None:
                    self.online.hush()
                return mu.pause()
            if act in ("next", "previous"):
                return mu.skip(back=act == "previous", count=a.get("count") or 1)
            if act == "seek":
                return mu.seek(float(a.get("seconds") or 0), absolute=bool(a.get("absolute")))
            if act == "loop":
                q = (a.get("query") or "song").lower()
                return mu.repeat("" if q == "off" else "all" if q in ("playlist", "album", "all") else "song")
            if act in ("favourite", "unfavourite"):
                return mu.favourite(act == "favourite")
            if act == "playlists":
                await mu.scan(if_older_s=5)
                names = list(mu.library.playlists())
                if not names:
                    return "No playlists yet. Make a folder in your music folder and it becomes one."
                listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
                return f"Your playlists are {listed}."
            if act == "similar":
                return await self._similar()
            if act == "now_playing":
                sp = getattr(mu, "spotify", None)
                ctl = sp and sp.control
                if sp is not None and sp.active and ctl is not None and ctl.connected:
                    try:
                        return await ctl.now_playing()
                    except Exception:  # noqa: BLE001 - fall back to what the speaker heard
                        pass
                return mu.now_playing()
            if act == "list":
                await mu.scan(if_older_s=5)
                return mu.library.summary()
            if act == "download":
                return mu.free.start(a.get("query", ""), a.get("count") or 25)
            return "I'm not sure how to do that with the music."
        except MusicError as e:
            return str(e)
        except Exception as e:  # noqa: BLE001 - say what happened instead of a vague "something went wrong"
            log.exception("music request failed")
            mu.error = f"{type(e).__name__}: {e}"[:200]
            return "Sorry, the music tripped up there. Give it another go?"

    async def _similar(self) -> str:
        """"More like this" (Plan S 3d): Spotify's own "related artists" is closed to new apps, so a small model names
        a similar artist (only the song's title and artist are sent) and that artist is played."""
        from ..groq import small_text
        from ..llm import LLMError
        state = getattr(self.music, "state", None)
        title, artist = getattr(state, "title", ""), getattr(state, "artist", "")
        if not (title or artist):
            return "I'm not sure what's playing, so I can't find more like it."
        first = (artist or "").split(",")[0].strip()
        system = ("You suggest music. Reply with just three artist names that sound like the song or artist given, comma "
                  "separated, nothing else. Never repeat the artist given.")
        prompt = f"Song: {title or 'unknown'}\nArtist: {artist or 'unknown'}"
        try:
            said, _who = await small_text(self.groq, self.llm, system, prompt, max_tokens=40, kind="similar")
        except (LLMError, Exception):  # noqa: BLE001 - say so rather than play something random
            return "I couldn't think of anything like it just now."
        names = [n.strip(" .\"'") for n in re.split(r"[,\n]", said) if n.strip(" .\"'")]
        names = [n for n in names if n.lower() != first.lower()][:3]
        if not names:
            return "I couldn't think of anything like it just now."
        got = await self._spotify("play", names[0], "artist")
        return f"Something like it, {names[0]}. {got}" if got else f"Something like it, {names[0]}."

    async def _spotify_extra(self, ctl, act: str, query: str) -> str:
        """The Spotify extras (Plan S 7a): queue a song, like it, say what was played, find a song by its words."""
        from ..spotify import SpotifyError
        try:
            if act == "play_next":
                return await ctl.play_next(query)
            if act in ("favourite", "unfavourite"):
                return await ctl.like_current(remove=act == "unfavourite")
            if act == "history":
                return await self._history(ctl, query)
            return await self._by_lyrics(query)
        except SpotifyError as e:
            return str(e)

    async def _history(self, ctl, when: str) -> str:
        """"What did we listen to yesterday": from Spotify's own record (it keeps the last 50 songs, so only recent days)."""
        from .. import listening_days
        start, end, name = listening_days.span(when, self.now())
        songs = await ctl.listened(start, end)
        return listening_days.sentence(songs, name)

    async def _by_lyrics(self, words: str) -> str:
        """Spotify can't search lyrics, so a small model names the song from the words (only the words are sent), and the
        song is played only if Spotify has something with that name."""
        from ..groq import small_text
        if not words.strip():
            return "What are the words you remember?"
        system = ("Name the song from the lyrics given. Reply with just: Title - Artist. If you don't know, reply: unknown.")
        try:
            said, _who = await small_text(self.groq, self.llm, system, f"Lyrics: {words[:200]}", max_tokens=30, kind="lyrics")
        except Exception:  # noqa: BLE001
            return "I couldn't work out which song that is just now."
        title, _, artist = said.strip(" .\"'").partition(" - ")
        if not title or title.lower().startswith("unknown"):
            return "I don't recognise those words, sorry."
        got = await self._spotify("play", f"{title} by {artist}" if artist else title, "track")
        if quick_failed(got):
            return f"That sounds like {title}" + (f" by {artist}" if artist else "") + ", but Spotify hasn't got it."
        return f"That sounds like {title}" + (f" by {artist}" if artist else "") + f". {got}"

    async def _spotify_control(self, ctl, act: str, a: dict) -> str:
        from ..spotify import SpotifyError
        try:
            if act in ("next", "previous"):
                said = ""
                for _ in range(max(1, min(10, int(a.get("count") or 1)))):
                    said = await ctl.skip(back=act == "previous")
                return said
            if act in ("shuffle", "unshuffle"):
                return await ctl.shuffle(act == "shuffle")
            if act == "seek":
                return await ctl.seek(float(a.get("seconds") or 0), absolute=bool(a.get("absolute")))
            q = (a.get("query") or "song").lower()
            return await ctl.repeat("" if q == "off" else "all" if q in ("playlist", "album", "all") else "song")
        except SpotifyError as e:
            return str(e)

    async def _spotify(self, act: str, query: str, kind: str, shuffle: bool = False) -> str:
        """Spotify through Buddy (the Mac's Spotify app, its sound on the radio)."""
        from ..spotify import SpotifyError
        sp = self.music.spotify
        ctl = sp.control
        if not sp.signed_in:
            return "The Spotify app isn't on the Mac yet, so I'll stick to your music folder for now."
        if ctl is None or not ctl.connected:
            return ("I'm not signed in to Spotify yet. Open Buddy's page on the Mac and connect Spotify, and I'll "
                    "play from it.")
        try:
            if act == "playlists":
                return await ctl.playlist_names()
            if act in ("next", "previous"):
                return await ctl.skip(back=act == "previous")
            if self.music.folder_active:
                self.music.paused = True  # the folder stops: Spotify takes over
            self.music.last_source = "spotify"
            said = await ctl.play(query if act == "play" else "", kind)
            if shuffle and act == "play":
                try:
                    await ctl.shuffle(True)
                except SpotifyError:
                    pass
            return said
        except SpotifyError as e:
            return str(e)

    async def tool_music(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        ctx["music_act"] = a.get("action", "play")
        said = await self._music(a)
        said = banter.music(said)
        if a.get("action") == "list":
            return said, "", []
        if quick_failed(said):
            if "Spotify" in said:
                return said + (" (Nothing was played. If you're sure which real song or artist they mean, call music again "
                               "with its real name, \"<title> by <artist>\". If not, ask them. Never play the closest "
                               "one just because it's close.)"), "", []
            return said + (" (Maybe it was misheard: call music with action list to see what's there and play "
                           "the closest match. If nothing's close, say it isn't in the folder.)"), "", []
        return said or "done", said, []

    async def intent_music(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        n = it.name
        if a.get("action") == "now_playing" and not (self.music and self.music.active):
            return None  # "what's that?" with nothing playing isn't about a song
        ctx["music_act"] = a.get("action", "play")
        return Reply(banter.music(await self._music(a)), intent=n)
