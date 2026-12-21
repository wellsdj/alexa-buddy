"""One record of what's playing (Plan S, 1b, Dec 2026).

Before, the answer to "is music on?" was worked out in three places that could disagree: the music folder player, the
Spotify speaker (was its sound heard lately?) and whatever Claude last said. After "off" the tail of the song made
Buddy think it was still on; "Playing X" was said before Spotify had started anything.

Now this object holds it, and everything reads from it: "what's this?", "is music on?", the stray-word check, the
evening rundown's "not over music" guard, what Buddy knows about itself (selfknow), and the lights. The writers are:
  - the music folder player (music.py): which track, paused or not;
  - the Spotify speaker (spotify_speaker.py): Spotify's sound reaching Buddy, and "off";
  - Spotify's controls (spotify.py): what Spotify itself says is playing (its own names for the song and artist).

It holds data only and does nothing by itself, so it costs nothing to keep: a few strings and numbers.
"""
from __future__ import annotations

import time

GAP_S = 2.0  # Spotify's sound must have been heard this recently for it to count as on (spotify_speaker.GAP_S + 0.5)
ITEM_FRESH_S = 25.0  # Spotify's own "this is playing" is trusted this long; after that a song may have moved on


class NowPlaying:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        # what plays
        self.source = ""  # "spotify", "folder" or "radio" (a web sound): what was started last
        self.title = ""
        self.artist = ""
        self.context = ""  # the playlist or album, if Spotify was asked for one
        self.confirmed = False  # Spotify itself said this (not just what was asked for)
        self.item_at = -1e9  # when the title was last confirmed
        self.started_at = 0.0  # wall-clock time the music last started
        # whether it's on, and who stopped it
        self.paused_by = ""  # "" (not paused), "user" ("off", "stop", "pause") or "buddy" (the other source took over)
        self.stopped_by_user_at = -1e9
        self.folder_on = False  # the music folder (or a web sound) is playing, even if waiting while Buddy talks
        self.spotify_connected = False  # the helper that takes Spotify's sound is talking to Buddy
        self.spotify_sound_at = -1e9  # Spotify's sound was last heard
        self.spotify_cut_at = -1e9  # Spotify was last cut ("off", or the folder took over): its tail isn't music
        self.level_db: float | None = None  # how loud the music being sent is (dB full scale), for the "for Buddy?" clues

    # ---------- what's on ----------
    @property
    def spotify_on(self) -> bool:
        return self.spotify_connected and self._clock() - self.spotify_sound_at < GAP_S

    @property
    def on(self) -> bool:
        return self.spotify_on or self.folder_on

    @property
    def playing_source(self) -> str:
        """Which one is on right now ("" if none). Never both: whichever started last wins."""
        if self.spotify_on and (not self.folder_on or self.source == "spotify"):
            return "spotify"
        if self.folder_on:
            return self.source if self.source in ("folder", "radio") else "folder"
        return ""

    def item_fresh(self) -> bool:
        return self._clock() - self.item_at < ITEM_FRESH_S

    # ---------- written by the music folder player ----------
    def folder(self, track, on: bool) -> None:
        """The folder player's state: `track` (a music.Track or None) and whether it's playing."""
        was = self.folder_on
        self.folder_on = bool(on and track is not None)
        if self.folder_on:
            radio = str(track.path).startswith(("http://", "https://"))
            if not was:
                self.started("radio" if radio else "folder")
            self._item("radio" if radio else "folder", track.title, track.artist, confirmed=True)
        elif was and not self.paused_by:
            self.paused_by = "buddy"  # (a user's "off" is recorded first, by user_stopped)

    # ---------- written by the Spotify speaker and controls ----------
    def spotify_sound(self, level_db: float | None = None) -> None:
        self.spotify_sound_at = self._clock()
        if level_db is not None:
            self.level_db = level_db

    def spotify_item(self, title: str, artist: str = "", context: str = "", confirmed: bool = True) -> None:
        """Spotify's own name for what's playing."""
        self._item("spotify", title, artist, confirmed, context)

    def _item(self, source: str, title: str, artist: str, confirmed: bool, context: str = "") -> None:
        if (source, title) != (self.source, self.title):
            self.started_at = time.time()  # a new song
        self.source, self.title, self.artist, self.context = source, title or "", artist or "", context
        self.confirmed, self.item_at = confirmed, self._clock()

    def started(self, source: str) -> None:
        """Music was asked for: nothing is held any more."""
        self.source, self.paused_by = source, ""
        if source == "spotify":
            self.spotify_cut_at = -1e9  # (asking for Spotify ends the hold after "off")

    def user_stopped(self) -> None:
        """"Off", "stop" or "pause": it stays stopped until they ask for music again."""
        self.paused_by, self.stopped_by_user_at = "user", self._clock()
        self.spotify_sound_at = -1e9

    def since_user_stopped(self) -> float:
        return self._clock() - self.stopped_by_user_at

    # ---------- what to say ----------
    def spoken_item(self) -> str:
        if not self.title:
            return ""
        return f"{self.title} by {self.artist}" if self.artist else self.title

    def describe(self) -> str:
        """"What's this?", from what's known (Spotify's own now-playing refreshes it first when it can)."""
        which = self.playing_source
        if not which:
            return "Nothing's playing right now."
        item = self.spoken_item() if self.source == which else ""
        if which == "spotify":
            return f"This is {item}, on Spotify." if item else "Something on Spotify."
        return f"This is {item}." if item else "Something's playing."

    def facts(self) -> str:
        """For Claude's fact sheet, so it never has to guess what's playing or why it stopped."""
        which = self.playing_source
        if which:
            line = f"playing {'on Spotify' if which == 'spotify' else 'from the music folder' if which == 'folder' else 'from the web'}"
            item = self.spoken_item() if self.source == which else ""
            if item:
                age = int(self._clock() - self.item_at)
                line += f": {item}" + ("" if self.confirmed else " (asked for; not confirmed yet)")
                if which == "spotify" and not self.item_fresh():
                    line += f" (that was so {age} seconds ago; Spotify may have moved on, so use the music tool's now_playing)"
            return f"NOW PLAYING: {line}."
        if self.paused_by == "user":
            ago = int(self.since_user_stopped())
            what = f" ({self.spoken_item()})" if self.title else ""
            return f"NOW PLAYING: nothing. The music{what} was stopped by Wells {ago} seconds ago and stays stopped until he asks."
        return "NOW PLAYING: nothing."
