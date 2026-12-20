"""Music: the music folder (buddy/music.py), or Spotify through Buddy's own speaker (spotify_speaker.py, spotify.py)."""
from __future__ import annotations

import logging
import re

from .. import intents
from ..music import MusicError
from .. import banter
from .base import Reply, quick_failed

log = logging.getLogger("buddy.brain")


class MusicSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "music", "description": "Play the tracks in the user's own music folder: music they love, where each folder is "
                                            "one of their playlists. action: play (query = a song, artist, "
                                            "album, style or playlist that's in the folder; no query = a mix of everything; "
                                            "playlists and albums play in order, shuffle = true for a random order), shuffle "
                                            "and unshuffle (what's playing now), "
                                            "pause, resume, next, previous (count = how many songs), seek (seconds: forward, or "
                                            "negative to go back), loop (query = song, playlist or off), now_playing, list "
                                            "(what's in the folder: use it for moods like 'something chill', then play the "
                                            "closest thing there), download (gets free, legal tracks of one style: query = "
                                            "the style, count = how many, up to 200; only when they ask). favourite or unfavourite "
                                            "acts on the song that's on (play query favourites plays them). spotify = true plays from "
                                            "Spotify instead (on Buddy's own speaker), only when they say Spotify: query = "
                                            "one of their Spotify playlists, a song, artist or 'liked songs'; playlists "
                                            "lists their Spotify playlists.",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["play", "shuffle", "unshuffle", "pause", "resume", "next", "previous", "now_playing",
                                                        "seek", "loop", "playlists", "favourite", "unfavourite", "list",
                                                        "download"]},
                "query": {"type": "string"}, "spotify": {"type": "boolean"}, "seconds": {"type": "integer"}, "shuffle": {"type": "boolean"}, "count": {"type": "integer"}, "kind": {"type": "string", "enum": ["track", "artist", "album", "playlist"]}}, "required": ["action"]}}},
    ]

    def _music_off(self) -> None:
        if self.online is not None:
            self.online.hush()
        if self.music is not None and self.music.active:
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
            if asked and sp is not None and act in ("play", "resume", "playlists"):
                return await self._spotify(act, re.sub(r"\bspotify\b", "", query, flags=re.I).strip(), a.get("kind", ""))
            if sp is not None and sp.active and act in ("next", "previous", "resume"):
                return await self._spotify(act, "", "")  # Spotify's on: skip on Spotify, not in the folder
            if act == "play":
                return await mu.play(query, a.get("kind", ""), shuffle=bool(a.get("shuffle")))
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

    async def _spotify(self, act: str, query: str, kind: str) -> str:
        """Spotify on Buddy's own speaker. Without the controls signed in, say how to use it from the app."""
        from ..spotify import SpotifyError
        sp = self.music.spotify
        ctl = sp.control
        if not sp.binary or not sp.signed_in:
            return "My Spotify speaker isn't set up on the Mac yet, so I'll stick to your music folder for now."
        if ctl is None or not ctl.connected:
            if act in ("next", "previous"):
                return "Skip it in the Spotify app for now: I'm not signed in to Spotify's controls yet."
            return (f"Open Spotify on your phone or Mac, tap the speakers icon and pick {sp.name}, and it'll play "
                    "through me. I can't choose what plays until I'm signed in to Spotify's controls.")
        try:
            if act == "playlists":
                return await ctl.playlist_names()
            if act in ("next", "previous"):
                return await ctl.skip(back=act == "previous")
            if self.music.folder_active:
                self.music.paused = True  # the folder stops: Spotify takes over
            return await ctl.play(query if act == "play" else "", kind)
        except SpotifyError as e:
            return str(e)

    async def tool_music(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        ctx["music_act"] = a.get("action", "play")
        said = await self._music(a)
        said = banter.music(said)
        if a.get("action") == "list":
            return said, "", []
        if quick_failed(said):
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
