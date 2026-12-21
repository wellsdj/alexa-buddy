"""Spotify's controls: "play my Jazz playlist on Spotify", pause, skip, "what's this song?" (back, Dec 2026).

The Spotify app on the Mac plays, and its sound goes to the radio, not the Mac's speakers (spotify_speaker.py);
this file tells Spotify what to play there, using Spotify's Web API. You make a free Spotify app once
(developer.spotify.com), its Client ID goes in Buddy's settings (spotify_client_id), and you sign in once at
http://127.0.0.1:8000/spotify/login. That uses Spotify's PKCE login, so there's no client secret, and only a refresh
token is kept (in data/spotify.json, readable only by you). Needs Spotify Premium.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import time
from datetime import datetime
import urllib.parse

import httpx

from .taste_rank import Plays, choose
from .config import Settings

log = logging.getLogger("buddy.spotify")

AUTH = "https://accounts.spotify.com/authorize"
TOKEN = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
SCOPES = ("user-read-playback-state user-modify-playback-state user-read-currently-playing user-read-private "
          "user-top-read playlist-read-private playlist-read-collaborative user-library-read "
          "user-library-modify user-read-recently-played")  # (Plan S 7a: likes and "what did we listen to"; needs a re-link)


DEVICE_KEEP_S = 120  # the Mac's Spotify device is remembered this long (saves a lookup on every command)
HEAR_WAIT_S = 5.0  # after Spotify says it's playing, its sound should reach Buddy within this long
NO_PERMISSION = ("Spotify's playing on the Mac, but the Mac isn't letting me take its sound yet. On the Mac, open "
                 "System Settings, then Privacy and Security, then Screen and System Audio Recording, and turn on "
                 "Buddy Audio. Then ask me again.")


class SpotifyError(Exception):
    pass


class Spotify:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0))
        self.path = settings.data_dir / "spotify.json"
        self.state = self._load()
        self._verifier: dict[str, str] = {}  # login "state" -> PKCE verifier
        self.speaker = None  # spotify_speaker.SpotifySpeaker: takes the Mac Spotify app's sound to the radio
        self._lists: list[dict] = []
        self._lists_at = 0.0
        self.taste_path = settings.data_dir / "spotify_taste.json"
        try:
            self.taste = json.loads(self.taste_path.read_text())  # what they listen to most, kept a day
        except (OSError, ValueError):
            self.taste = {}
        self._tasting = False
        self.last_device = ""
        self.playing_item: dict | None = None  # what Spotify itself said is playing, when it last confirmed a start
        self._device, self._device_at = None, 0.0  # the Mac's Spotify, remembered for DEVICE_KEEP_S
        self.last_error = ""
        self.plays = Plays(settings.data_dir / "spotify_plays.json")  # how often Buddy has played each song
        self.start_over_at = 0.0  # a song was just asked for: if its first seconds were lost under Buddy's voice, restart it

    # ---------- saved login ----------
    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        self.path.write_text(json.dumps(self.state, indent=2))
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    @property
    def client_id(self) -> str:
        return (self.settings.get("spotify_client_id") or "").strip()

    @property
    def connected(self) -> bool:
        return bool(self.client_id and self.state.get("refresh_token"))

    def status(self) -> dict:
        return {"client_id": bool(self.client_id), "connected": self.connected,
                "account": self.state.get("account", ""), "plan": self.state.get("plan", ""),
                "last_error": self.last_error, "device": self.last_device}

    def disconnect(self) -> None:
        self.state = {}
        self._save()

    # ---------- login (PKCE) ----------
    def login_url(self, redirect_uri: str) -> str:
        if not self.client_id:
            raise SpotifyError("Add your Spotify Client ID in Settings first.")
        verifier = secrets.token_urlsafe(64)[:96]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        self._verifier = {state: verifier}
        return AUTH + "?" + urllib.parse.urlencode({
            "client_id": self.client_id, "response_type": "code", "redirect_uri": redirect_uri,
            "code_challenge_method": "S256", "code_challenge": challenge, "scope": SCOPES, "state": state})

    async def finish_login(self, code: str, state: str, redirect_uri: str) -> None:
        verifier = self._verifier.pop(state, None)
        if not verifier:
            raise SpotifyError("That login link has expired. Press Connect Spotify again.")
        r = await self.client.post(TOKEN, data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": self.client_id, "code_verifier": verifier})
        if r.status_code != 200:
            raise SpotifyError(f"Spotify said no ({r.status_code}): {r.text[:200]}")
        self._store_token(r.json())
        try:
            me = await self._api("GET", "/me") or {}
            self.state["account"] = me.get("display_name") or me.get("id", "")
            self.state["plan"] = me.get("product", "")  # what Spotify says: "premium", "free", ...
            self._save()
        except SpotifyError:
            pass

    def _store_token(self, tok: dict) -> None:
        self.state["access_token"] = tok["access_token"]
        self.state["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
        if tok.get("refresh_token"):
            self.state["refresh_token"] = tok["refresh_token"]
        if tok.get("scope"):
            self.state["scope"] = tok["scope"]  # what Spotify let this link do (likes and history need the newer ones)
        self._save()

    async def _token(self) -> str:
        if not self.connected:
            raise SpotifyError("Spotify isn't connected yet. Connect it in Buddy's settings.")
        if self.state.get("access_token") and time.time() < self.state.get("expires_at", 0):
            return self.state["access_token"]
        try:
            r = await self.client.post(TOKEN, data={"grant_type": "refresh_token", "client_id": self.client_id,
                                                    "refresh_token": self.state["refresh_token"]})
        except httpx.HTTPError as e:
            raise SpotifyError(f"couldn't reach Spotify: {e}") from e
        if r.status_code != 200:
            if r.status_code in (400, 401):
                self.state.pop("refresh_token", None)
                self._save()
            raise SpotifyError("Spotify logged me out. Press Connect Spotify in the settings again.")
        self._store_token(r.json())
        return self.state["access_token"]

    async def _api(self, method: str, path: str, **kw):
        token = await self._token()
        try:
            r = await self.client.request(method, API + path, headers={"Authorization": f"Bearer {token}"}, **kw)
        except httpx.HTTPError as e:
            raise SpotifyError(f"couldn't reach Spotify: {e}") from e
        if r.status_code == 204 or not r.content:
            return None
        if r.status_code >= 400:
            try:
                err = r.json().get("error", {})
                reason, msg = err.get("reason", ""), err.get("message", "")
            except ValueError:
                reason, msg = "", r.text[:200]
            self.last_error = f"{r.status_code} {reason or msg}"
            if reason == "NO_ACTIVE_DEVICE" or (r.status_code == 404 and path.startswith("/me/player")):
                raise SpotifyError("NO_DEVICE")
            if r.status_code == 403 and "PREMIUM" in (reason + msg).upper():
                raise SpotifyError("Spotify isn't letting me in just yet. It says the account needs Premium, and "
                                   "it can take a few hours to notice. Let's try again a bit later.")
            if r.status_code == 403 and path.startswith("/me/player") and "restriction violated" in (reason + msg).lower():
                # Spotify refusing a command because it's already so ("play" while it plays): nothing's wrong, and the
                # callers check what really happened. Never read out (20 Dec 2026: "Spotify error 403 ... Restriction
                # violated").
                log.info("spotify: harmless refusal on %s: %s", path, msg or reason)
                return None
            log.warning("spotify: %s %s -> %s", method, path, self.last_error)
            raise SpotifyError(_friendly(r.status_code))
        try:
            return r.json()
        except ValueError:  # Dec 2026: pause and play answer 200 with a body that isn't JSON; it worked
            return None

    # ---------- devices ----------
    async def devices(self) -> list[dict]:
        return ((await self._api("GET", "/me/player/devices")) or {}).get("devices", [])

    async def _pick_device(self) -> dict | None:
        """The Spotify app on this Mac (its sound goes to the radio). Never another device: "play X" means here.
        Opens the app (in the background) if it isn't running."""
        sp = self.speaker
        want = sp.name if sp else ""
        for attempt in range(12):
            devs = [d for d in await self.devices() if not d.get("is_restricted")]
            for d in devs:
                if _same_name(d.get("name"), want):
                    return d
            if attempt == 0 and sp is not None and sp.signed_in:
                await asyncio.to_thread(_open_spotify)
            elif attempt == 0:
                break
            await asyncio.sleep(1.0)
        raise SpotifyError(self._speaker_missing())

    def _speaker_missing(self) -> str:
        """The Mac's Spotify app isn't in Spotify's list: say why."""
        sp = self.speaker
        if sp is None or not sp.signed_in:
            return "The Spotify app isn't on the Mac. Install it there and sign in, then ask me again."
        return ("Spotify on the Mac isn't showing up. Open the Spotify app on the Mac and check it's signed in, "
                "then ask me again.")

    async def _ready_device(self) -> dict:
        d = self._device if time.monotonic() - self._device_at < DEVICE_KEEP_S else None
        if d is not None:
            sp = self.speaker
            if sp is None or getattr(sp, "connected", True):
                return d
        d = await self._find_device()
        self._device, self._device_at = d, time.monotonic()
        return d

    async def _find_device(self) -> dict:
        """The Mac's Spotify app, ready to play through Buddy: its sound is being taken (so nothing comes out of the
        Mac's speakers), and playback is handed to it if it isn't active."""
        sp = self.speaker
        if sp is not None and not await sp.ensure():
            raise SpotifyError(sp.error or "I can't take Spotify's sound on the Mac just yet. Give me a moment and "
                               "ask again.")
        d = await self._pick_device()
        if not d:
            raise SpotifyError(self._speaker_missing())
        if not d.get("is_active"):
            try:
                await self._api("PUT", "/me/player", json={"device_ids": [d["id"]], "play": False})
            except SpotifyError as e:
                log.info("couldn't hand playback to %s: %s", d.get("name"), e)
        self.last_device = d.get("name", "")
        return {**d, "is_active": True}

    async def _with_device(self, method: str, path: str, **kw):
        """Run a player command on the chosen device (picking and waking one if needed)."""
        d = await self._ready_device()
        if method == "PUT" and path.startswith("/me/player/play") and self.speaker is not None:
            self.speaker.note_start()  # they asked for music: the hold after "off" ends now
        sep = "&" if "?" in path else "?"
        try:
            return await self._api(method, f"{path}{sep}device_id={d['id']}", **kw)
        except SpotifyError as e:
            if str(e) != "NO_DEVICE":
                raise
            if self._device is not None:  # the remembered device went (Spotify restarted): look again, once
                self._device = None
                return await self._with_device(method, path, **kw)
            raise SpotifyError(f"Spotify on {d.get('name', 'that device')} isn't answering. Give the app a tap "
                               "to wake it up, then ask me again.") from e

    async def _is_playing(self, tries: int = 12, want: str = "", context: str = "") -> bool:
        """Spotify says it's playing (and, when told what was asked for, that it's THAT: `want` is a track's uri,
        `context` a playlist's, album's or artist's). What Spotify itself reports is kept in self.playing_item
        and written to the one record of what's playing, so "Playing X" is never said before Spotify has X."""
        self.playing_item = None
        for _ in range(tries):
            await asyncio.sleep(0.25)
            try:
                st = await self._api("GET", "/me/player")
            except SpotifyError:
                continue
            if st and st.get("is_playing"):
                item = st.get("item") or None
                if item and want and not _is_item(item, want):
                    continue  # still the last song: Spotify hasn't moved to the new one yet
                ctx_uri = (st.get("context") or {}).get("uri", "")
                if context and ctx_uri and ctx_uri != context:
                    continue
                if st.get("currently_playing_type") == "ad":
                    item = None
                await self._check_heard()
                self._note_item(item, confirmed=bool(item and (want or context)) or bool(item))
                return True
        return False

    def _note_item(self, item: dict | None, confirmed: bool = True) -> None:
        """Spotify's own name for what's playing goes into the one record (nowplaying.py)."""
        self.playing_item = item
        if item and confirmed:
            self.plays.add(item.get("uri", ""))
        record = getattr(self.speaker, "state", None)
        if item and item.get("name") and record is not None:
            record.spotify_item(item["name"], _artists(item), confirmed=confirmed)

    def _said(self, name: str, artists: str) -> str:
        """"Name by Artists" as Spotify itself spells them, once it has said what's playing; else as asked for."""
        item = self.playing_item or {}
        if item.get("name"):
            return f"{item['name']} by {_artists(item)}" if _artists(item) else item["name"]
        return f"{name} by {artists}" if artists else name

    async def refresh_now(self) -> None:
        """Ask Spotify what's playing and write it in the record (when sound starts, and when asked "what's this?")."""
        try:
            cur = await self._api("GET", "/me/player/currently-playing")
        except SpotifyError:
            return
        self._note_item((cur or {}).get("item"))

    async def _check_heard(self) -> None:
        """Spotify says it's playing: check its sound is reaching Buddy. If not, the Mac hasn't allowed Buddy Audio to
        take it yet: pause (so it doesn't play on the Mac unheard) and say how to allow it."""
        sp = self.speaker
        if sp is None or not getattr(sp, "connected", False):
            return
        end = time.monotonic() + HEAR_WAIT_S
        while time.monotonic() < end:
            if sp.heard_within(HEAR_WAIT_S + 3):
                return
            await asyncio.sleep(0.1)
        try:
            await self._api("PUT", "/me/player/pause")
        except SpotifyError:
            pass
        raise SpotifyError(NO_PERMISSION)

    # ---------- what Buddy can do ----------
    async def play(self, query: str = "", kind: str = "") -> str:
        """Play something by name, or just resume. Checks it really started. Returns what to say."""
        query = (query or "").strip()
        if not query:
            await self._with_device("PUT", "/me/player/play")
            return "" if await self._is_playing() else self._not_started()
        if _norm(re.sub(r"^(me|us)\s+", "", query.lower())) in GENERIC:
            return await self._play_my_music()
        if _norm(re.sub(r"^(my|me|the)\s+", "", query.lower())) in LIKED:
            return await self._play_liked()
        fav = FAVOURITE_ARTIST.search(query)
        if fav:  # "my favourite artist" / "my top artists": theirs, not a search for those words (20 Dec 2026)
            top = [a for a in (self.taste.get("artists") or []) if a]
            if fav.group(2).lower().endswith("s") or not top:
                return await self._play_my_music()
            said = await self.play(top[0], "artist")
            return said.replace(f"Playing {top[0]}", f"Playing {top[0]}, your top artist", 1)
        if _is_dj(query):  # Spotify's own DJ, not a search for the words "the dj mode" (20 Dec 2026)
            return await self._play_dj()
        own = await self._own_playlist(query) if kind in ("", "playlist") else None
        if own:  # one of their own playlists comes first ("play my jazz playlist")
            await self._with_device("PUT", "/me/player/play", json={"context_uri": own["uri"]})
            return f"Playing your {own['name']} playlist." if await self._is_playing(context=own["uri"]) \
                else self._not_started()
        self.refresh_taste_soon()
        known = self.known_track(query) if kind in ("", "track") else None
        if known:  # a song they love, by its name ("play Gravity"): theirs, not a stranger's cover
            await self._with_device("PUT", "/me/player/play", json={"uris": [known["uri"]]})
            if await self._is_playing(want=known["uri"]):
                return f"Playing {self._said(known['name'], known['artist'])} on Spotify."
            return self._not_started()
        kinds = [kind] if kind in ("track", "artist", "album", "playlist") else ["track", "artist", "playlist"]
        search = re.sub(r"^(some|a bit of|a little|a few|me)\s+", "", query.lower()) or query
        found = await self._api("GET", "/search", params={"q": search, "type": ",".join(kinds), "limit": 10})
        ranked = self._known_first(found or {})
        pick = _best(ranked, query, kinds)
        if pick and pick[0] == "track":
            chosen, other = await self._choose_track(ranked, query)
            if other:
                return f"Do you mean {self._title(chosen)}, or {self._title(other)}?"
            if chosen:
                pick = ("track", chosen)
        if not pick:
            return f"I couldn't find {query} on Spotify."
        if not _vague(query) and not _fits(pick[1], query) and not self._is_known(pick[1]):
            # Nothing found has their words in it ("the dj mode" -> "Django"; "a mech" -> an unrelated song):
            # say what it was instead of playing something random (20 Dec 2026).
            item = pick[1]
            by = ", ".join(a["name"] for a in item.get("artists", [])[:1])
            closest = f"{item.get('name', '')}" + (f" by {by}" if by else "")
            return (f"I couldn't find anything called {query} on Spotify. The closest was {closest}, which didn't "
                    f"sound right, so I haven't played it. Say \"play {item.get('name', '')}\" if you want it, or "
                    "tell me another way.")
        item_kind, item = pick
        body = {"uris": [item["uri"]]} if item_kind == "track" else {"context_uri": item["uri"]}
        try:
            await self._with_device("PUT", "/me/player/play", json=body)
            started = await self._is_playing(want=item["uri"] if item_kind == "track" else "",
                                             context=item["uri"] if item_kind != "track" else "")
        except SpotifyError as e:
            if item_kind == "track" or "anywhere" in str(e) or "answering" in str(e):
                raise
            started = False
        if not started and item_kind != "track":
            # Some playlists (Spotify's own, for example) won't play for apps like Buddy:
            # play the top songs for the same search instead.
            uris = []
            for offset in (0, 10):  # Spotify allows 10 search results at a time (since Feb 2026)
                tracks = await self._api("GET", "/search", params={"q": search, "type": "track", "limit": 10,
                                                                   "offset": offset})
                uris += [t["uri"] for t in ((tracks or {}).get("tracks") or {}).get("items") or [] if t and t.get("uri")]
            if uris:
                await self._with_device("PUT", "/me/player/play", json={"uris": uris})
                started = await self._is_playing()
                item_kind, item = "mix", {"name": query}
        if not started:
            return self._not_started()
        self.start_over_at = time.monotonic()
        where = " on Spotify"
        if item_kind == "track":
            return f"Playing {self._said(item['name'], _artists(item))}{where}."
        if item_kind == "mix":
            return f"Here's some {item['name']}{where}."
        return f"Playing {item['name']}{where}."

    async def my_playlists(self) -> list[dict]:
        """Their own (and followed) playlists, kept for five minutes."""
        if time.time() - self._lists_at < 1800 and self._lists:
            return self._lists
        found: list[dict] = []
        for offset in range(0, 200, 50):
            page = await self._api("GET", "/me/playlists", params={"limit": 50, "offset": offset}) or {}
            found += [{"name": p.get("name") or "", "uri": p["uri"]} for p in page.get("items") or []
                      if p and p.get("uri")]
            if not page.get("next"):
                break
        self._lists, self._lists_at = found, time.time()
        return found

    async def _own_playlist(self, query: str) -> dict | None:
        q = _norm(re.sub(r"\b(my|the|playlist|play ?list)\b", " ", query.lower()))
        if not q:
            return None
        try:
            lists = await self.my_playlists()
        except SpotifyError:
            return None  # signed in before playlists were allowed: plain search instead
        for p in lists:
            if _norm(p["name"]) == q:
                return p
        return next((p for p in lists if len(q) >= 3 and q in _norm(p["name"])), None)

    # ---------- what they like (top artists and songs, liked songs), so Buddy knows their music ----------
    def refresh_taste_soon(self) -> None:
        if self.connected and not self._tasting and time.time() - float(self.taste.get("at", 0)) > 12 * 3600:
            try:
                asyncio.get_running_loop().create_task(self.refresh_taste())
            except RuntimeError:
                pass

    async def refresh_taste(self) -> dict:
        """Their top artists and songs (the last six months) and newest liked songs, from Spotify. Kept in
        data/spotify_taste.json, refreshed twice a day at most."""
        self._tasting = True
        try:
            def song(t):
                return {"name": t.get("name", ""), "artist": ", ".join(a["name"] for a in t.get("artists", [])[:2]),
                        "uri": t.get("uri", "")}
            top_a = await self._api("GET", "/me/top/artists", params={"limit": 15, "time_range": "medium_term"}) or {}
            top_t = await self._api("GET", "/me/top/tracks", params={"limit": 20, "time_range": "medium_term"}) or {}
            liked = await self._api("GET", "/me/tracks", params={"limit": 50}) or {}
            ranks: dict[str, float] = {}
            for span in ("long_term", "medium_term", "short_term"):  # (the same song in more than one counts once, at its best)
                got = await self._api("GET", "/me/top/tracks", params={"limit": 50, "time_range": span}) or {}
                items = [i for i in got.get("items") or [] if i and i.get("uri")]
                for n, i in enumerate(items):
                    ranks[i["uri"]] = max(ranks.get(i["uri"], 0.0), 1.0 - n / max(50, len(items)))
            self.taste = {
                "ranks": ranks,
                "at": time.time(),
                "artists": [a.get("name", "") for a in top_a.get("items") or [] if a],
                "top": [song(t) for t in top_t.get("items") or [] if t and t.get("uri")],
                "liked": [song(i["track"]) for i in liked.get("items") or [] if i and (i.get("track") or {}).get("uri")],
                "playlists": [p["name"] for p in await self.my_playlists() if p["name"]][:30],
            }
            self.taste_path.write_text(json.dumps(self.taste, indent=1))
            try:
                self.taste_path.chmod(0o600)
            except OSError:
                pass
            log.info("spotify: knows %d top artists, %d top songs, %d liked songs", len(self.taste["artists"]),
                     len(self.taste["top"]), len(self.taste["liked"]))
        except SpotifyError as e:
            log.info("spotify: couldn't read their taste: %s", e)
        finally:
            self._tasting = False
        return self.taste

    def _songs(self) -> list[dict]:
        return list(self.taste.get("top") or []) + list(self.taste.get("liked") or [])

    def known_track(self, query: str) -> dict | None:
        """One of their own top or liked songs, named ("Gravity", "Gravity by Lincoln", "the song Gravity")."""
        q = re.sub(r"^(the (song|track|tune)|my (song|track))\s+", "", (query or "").lower().strip())
        q = re.sub(r"\s+(song|track)$", "", q)
        nq = _norm(q)
        if len(nq) < 3:
            return None
        for s in self._songs():
            n, a = _norm(s["name"]), _norm(s["artist"])
            if nq in (n, n + a, n + "by" + a) or (nq.startswith(n) and len(n) >= 4 and a and a[:4] in nq[len(n):]):
                return s
        return None

    def _is_known(self, item: dict) -> bool:
        """One of their own songs, or by an artist they listen to."""
        uris = {x["uri"] for x in self._songs()}
        artists = {_norm(a) for a in self.taste.get("artists") or []} | {_norm(x["artist"].split(",")[0])
                                                                           for x in self._songs()}
        names = [_norm(a.get("name", "")) for a in item.get("artists") or []]
        return item.get("uri") in uris or any(n and n in artists for n in names)

    async def _play_dj(self) -> str:
        """Spotify's DJ (the voice that picks songs for you). It only exists on Premium, and Spotify may refuse
        apps like Buddy: then say so and how to start it, never play something else instead."""
        try:
            await self._with_device("PUT", "/me/player/play", json={"context_uri": DJ_URI})
            if await self._is_playing(tries=8):
                return "Here's your Spotify DJ."
        except SpotifyError as e:
            if "anywhere" in str(e) or "answering" in str(e):
                raise
            log.info("spotify: the DJ wouldn't start: %s", e)
        return ("Spotify wouldn't start the DJ for me. You can tap DJ in the Spotify app on the Mac and I'll play it "
                "through the radio, or I can play a mix of your favourites instead.")

    @staticmethod
    def _title(item: dict) -> str:
        by = _artists(item)
        return f"{item.get('name', '')} by {by}" if by else item.get("name", "")

    async def _choose_track(self, found: dict, query: str) -> tuple[dict | None, dict | None]:
        """Of the songs that match what they said, the one they most likely mean (and a second, if it's too close to call)."""
        items = [i for i in (found.get("tracks") or {}).get("items") or [] if i and i.get("uri") and _fits(i, query)]
        exact = [i for i in items if _norm(i.get("name")) == _norm(re.sub(r"\s+by\s+.*$", "", query, flags=re.I))]
        items = exact or items
        if len(items) < 2:
            return (items[0] if items else None), None
        liked: set[str] = set()
        if self.can("user-library-read"):
            try:
                ids = ",".join(i["uri"].rsplit(":", 1)[-1] for i in items[:50])
                flags = await self._api("GET", "/me/tracks/contains", params={"ids": ids}) or []
                liked = {i["uri"] for i, f in zip(items, flags) if f}
            except (SpotifyError, KeyError):
                pass
        artists = {_norm(a) for a in self.taste.get("artists") or []} | {_norm(s["artist"].split(",")[0])
                                                                           for s in self._songs()}
        return choose(items, self.taste.get("ranks") or {}, liked, self.plays, artists)

    async def rewind_if_late(self) -> None:
        """A song asked for a moment ago has been playing under Buddy's voice ("Playing ..."), so the radio missed its
        start: play it from the beginning. Does nothing if it only just began, or the request is old."""
        if not self.start_over_at or time.monotonic() - self.start_over_at > 45:
            self.start_over_at = 0.0
            return
        self.start_over_at = 0.0
        try:
            st = await self._api("GET", "/me/player") or {}
            if int(st.get("progress_ms") or 0) > 1500:
                await self._with_device("PUT", "/me/player/seek?position_ms=0")
        except SpotifyError:
            pass

    def _known_first(self, found: dict) -> dict:
        """Search results with their own songs and favourite artists moved to the front."""
        uris = {s["uri"] for s in self._songs()}
        artists = {_norm(a) for a in self.taste.get("artists") or []} | {_norm(s["artist"].split(",")[0])
                                                                           for s in self._songs()}

        def known(item: dict) -> bool:
            names = [_norm(a.get("name", "")) for a in item.get("artists") or []] + [_norm(item.get("name", ""))]
            return item.get("uri") in uris or any(n and n in artists for n in names)
        out = dict(found)
        for k in ("tracks", "artists", "albums"):
            items = ((found.get(k) or {}).get("items")) or []
            if items:
                out[k] = {**found[k], "items": sorted([i for i in items if i], key=lambda i: not known(i))}
        return out

    def taste_line(self) -> str:
        """For Claude: their music, in one line."""
        t = self.taste
        if not t:
            return ""
        parts = []
        if t.get("artists"):
            parts.append("top artists " + ", ".join(t["artists"][:12]))
        songs = [f"{s['name']} by {s['artist']}" for s in (t.get("top") or [])[:10]]
        if songs:
            parts.append("most played " + "; ".join(songs))
        liked = [f"{s['name']} by {s['artist']}" for s in (t.get("liked") or [])[:8]]
        if liked:
            parts.append("newest liked " + "; ".join(liked))
        if t.get("playlists"):
            parts.append("playlists " + ", ".join(t["playlists"][:20]))
        return ("Their Spotify (what they know and like): " + ". ".join(parts) + ".")[:1400]

    async def playlist_names(self) -> str:
        names = [p["name"] for p in await self.my_playlists() if p["name"]][:12]
        if not names:
            return "You haven't got any playlists on Spotify."
        listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        return f"Your Spotify playlists are {listed}."

    async def _play_liked(self) -> str:
        uris = []
        for offset in (0, 50):
            page = await self._api("GET", "/me/tracks", params={"limit": 50, "offset": offset}) or {}
            uris += [(i.get("track") or {}).get("uri") for i in page.get("items") or []]
        uris = [u for u in uris if u]
        if not uris:
            return "You haven't liked any songs on Spotify yet."
        import random
        random.shuffle(uris)
        await self._with_device("PUT", "/me/player/play", json={"uris": uris})
        return "Here are your liked songs." if await self._is_playing() else self._not_started()

    async def _play_my_music(self) -> str:
        """"Play some music", "play a mix": their own songs, shuffled, straight from what Buddy already knows of their
        taste (no waiting on Spotify), led by the artists they like for mixes (setting spotify_mix_artists, kept on the
        Mac). Else carry on what was last on."""
        import random
        songs, seen = [], set()
        for song in self._songs():
            if song.get("uri") and song["uri"] not in seen:
                seen.add(song["uri"])
                songs.append(song)
        mix_artists = [a.strip().lower() for a in str(self.settings.get("spotify_mix_artists", "")).split(",")
                       if a.strip()]
        lead = [x for x in songs if any(a in (x.get("artist") or "").lower() for a in mix_artists)]
        rest = [x for x in songs if x not in lead]
        if mix_artists and len(lead) < 15:  # a few more of theirs from Spotify (one quick search)
            try:
                found = await self._api("GET", "/search", params={"q": f"artist:{mix_artists[0]}", "type": "track",
                                                                  "limit": 10})
                for t in ((found or {}).get("tracks") or {}).get("items") or []:
                    by = " ".join(a.get("name", "") for a in (t or {}).get("artists") or []).lower()
                    if t and t.get("uri") and t["uri"] not in seen and mix_artists[0] in by:
                        seen.add(t["uri"])
                        lead.append({"uri": t["uri"]})
            except SpotifyError:
                pass
        random.shuffle(lead)
        random.shuffle(rest)
        uris = [x["uri"] for x in mix(lead, rest)]
        if not uris:
            try:  # nothing known yet: ask Spotify for their most played
                top = await self._api("GET", "/me/top/tracks", params={"limit": 10, "time_range": "medium_term"})
                uris = [t["uri"] for t in (top or {}).get("items", []) if t and t.get("uri")]
                random.shuffle(uris)
            except SpotifyError:
                uris = []
        if uris:
            await self._with_device("PUT", "/me/player/play", json={"uris": uris[:100]})
            if await self._is_playing():
                return "Here's a mix of your favourites on Spotify."
            return self._not_started()
        await self._with_device("PUT", "/me/player/play")
        return "Carrying on where you left off." if await self._is_playing() else self._not_started()

    def _not_started(self) -> str:
        return "I asked Spotify to play it, but it hasn't started. Give it another go in a moment?"

    # ---------- Plan S 7a: the queue, likes and listening history ----------
    RELINK = ("I need a fresh Spotify link for that. Open Buddy's page on the Mac, disconnect Spotify and connect it "
              "again, and I'll be able to.")

    def can(self, scope: str) -> bool:
        """Does this link have that permission? (True when Spotify hasn't said yet: then the call itself finds out.)"""
        have = self.state.get("scope")
        return True if not have else scope in have.split()

    async def _needs_relink(self, call, scope: str = ""):
        """Run a call that needs the newer permissions; if the link is too old, say how to renew it."""
        if scope and not self.can(scope):
            raise SpotifyError(self.RELINK)
        try:
            return await call()
        except SpotifyError as e:
            if "wouldn't do that" in str(e) or "slow down" in str(e):
                if "403" in self.last_error or "401" in self.last_error:
                    raise SpotifyError(self.RELINK) from e
            raise

    async def find_track(self, query: str) -> dict | None:
        found = await self._api("GET", "/search", params={"q": query, "type": "track", "limit": 5}) or {}
        items = [i for i in (found.get("tracks") or {}).get("items") or [] if i and i.get("uri")]
        known = [i for i in items if self._is_known(i)]
        return (known or items or [None])[0]

    async def play_next(self, query: str = "") -> str:
        """Put a song next in the queue ("play X next"); with no name, the one that's playing now again."""
        item = await self.find_track(query) if query else self.playing_item
        if not item or not item.get("uri"):
            return f"I couldn't find {query} on Spotify." if query else "I'm not sure what's playing."
        await self._with_device("POST", f"/me/player/queue?uri={item['uri']}")
        return "Queued."

    async def like_current(self, remove: bool = False) -> str:
        item = self.playing_item
        if not (item and item.get("id")):
            await self.refresh_now()
            item = self.playing_item
        if not (item and item.get("id")):
            return "I'm not sure what's playing, so I can't like it."
        await self._needs_relink(lambda: self._api("DELETE" if remove else "PUT", f"/me/tracks?ids={item['id']}"),
                                 "user-library-modify")
        what = self._said(item["name"], _artists(item))
        return "Unliked." if remove else "Liked."

    async def listened(self, since: float = 0.0, until: float = 0.0, limit: int = 50) -> list[dict]:
        """What was played, newest first, as {name, artist, at}; Spotify keeps only the last 50 songs."""
        got = await self._needs_relink(lambda: self._api("GET", "/me/player/recently-played", params={"limit": limit}),
                                        "user-read-recently-played") or {}
        out = []
        for h in got.get("items") or []:
            tr = h.get("track") or {}
            try:
                at = datetime.fromisoformat(str(h.get("played_at", "")).replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if tr.get("name") and at >= since and (not until or at < until):
                out.append({"name": tr["name"], "artist": _artists(tr), "at": at})
        return out

    async def pause(self) -> str:
        await self._with_device("PUT", "/me/player/pause")
        return ""

    async def resume(self) -> str:
        """Carry on after Buddy has spoken (no checks: it was playing a moment ago)."""
        await self._with_device("PUT", "/me/player/play")
        return ""

    async def skip(self, back: bool = False) -> str:
        await self._with_device("POST", "/me/player/previous" if back else "/me/player/next")
        return ""

    async def shuffle(self, on: bool) -> str:
        await self._with_device("PUT", f"/me/player/shuffle?state={'true' if on else 'false'}")
        return "Shuffle's on." if on else "Shuffle's off."

    async def repeat(self, mode: str) -> str:
        """mode: "song", "all" (the playlist or album) or "" (off)."""
        state = {"song": "track", "all": "context"}.get(mode, "off")
        await self._with_device("PUT", f"/me/player/repeat?state={state}")
        return {"track": "Looping this song.", "context": "Looping the playlist.", "off": "Looping's off."}[state]

    async def seek(self, seconds: float, absolute: bool = False) -> str:
        if absolute:
            ms = max(0, int(seconds * 1000))
        else:
            st = await self._api("GET", "/me/player") or {}
            ms = max(0, int(st.get("progress_ms") or 0) + int(seconds * 1000))
        await self._with_device("PUT", f"/me/player/seek?position_ms={ms}")
        return ""

    async def set_volume(self, percent: int) -> str:
        percent = max(0, min(100, int(percent)))
        await self._with_device("PUT", f"/me/player/volume?volume_percent={percent}")
        return f"Music at {percent} percent."

    async def now_playing(self) -> str:
        cur = await self._api("GET", "/me/player/currently-playing")
        item = (cur or {}).get("item")
        if not item:
            return "Nothing's playing on Spotify right now."
        self._note_item(item)
        artists = _artists(item)
        return f"This is {item['name']} by {artists}." if artists else f"This is {item['name']}."


def _friendly(status: int) -> str:
    """What to say when Spotify refuses something: never its status code or its wording (that's kept in last_error)."""
    if status == 429:
        return "Spotify's asking me to slow down. Give it a few seconds and try again."
    if status >= 500:
        return "Spotify's having a wobble at their end. Try again in a moment?"
    return "Spotify wouldn't do that just now. Try again in a moment?"


def _artists(item: dict) -> str:
    return ", ".join(a["name"] for a in (item.get("artists") or [])[:2] if a and a.get("name"))


def _is_item(item: dict, uri: str) -> bool:
    """Spotify's playing item is the track asked for (it may be a relinked copy for this country)."""
    return uri in (item.get("uri"), (item.get("linked_from") or {}).get("uri"))


LIKED = {"likedsongs", "likes", "likedmusic", "favouritesongs", "savedsongs", "likedones"}
GENERIC = {"music", "somemusic", "something", "anything", "asong", "somesongs", "songs", "tunes", "sometunes",
           "somethinggood", "mymusic", "mysongs", "myfavourites", "myfavorites", "somethingnice", "atune",
           "mix", "amix", "mymix", "mymixes", "somemixes", "mixes", "amixofmyfavourites", "myusual"}


def mix(lead: list, rest: list) -> list:
    """Two of the mix artists' songs, then one of the others, and so on."""
    out, li, ri = [], 0, 0
    while li < len(lead) or ri < len(rest):
        for _ in range(2):
            if li < len(lead):
                out.append(lead[li])
                li += 1
        if ri < len(rest):
            out.append(rest[ri])
            ri += 1
    return out


def _same_name(a, b) -> bool:
    from .spotify_speaker import same_name
    return same_name(a or "", b or "")


def _open_spotify() -> None:
    import subprocess
    subprocess.run(["open", "-g", "-j", "-a", "Spotify"], capture_output=True, timeout=30)


FAVOURITE_ARTIST = re.compile(r"\b(top|favou?rites?|fave|best|most (?:played|listened(?: to)?))\b(?:\s+\w+){0,2}?\s+"
                              r"(artists?|singers?|bands?|rappers?)\b", re.I)
DJ_NEXT = {"", "mode", "x", "thing", "guy", "feature", "voice", "on", "for", "please", "now", "again", "um", "uh",
           "c", "then", "thingy", "bit"}


def _is_dj(query: str) -> bool:
    """Spotify's DJ ("the DJ mode", "my DJ", "Spotify DJ"), not an artist called DJ something ("DJ Khaled")."""
    t = re.sub(r"\bd\.?\s?j\b\.?", "dj", (query or "").lower())
    words = re.findall(r"[a-z0-9']+", t)
    for i, w in enumerate(words):
        if w == "dj":
            nxt = words[i + 1] if i + 1 < len(words) else ""
            if nxt in DJ_NEXT:
                return True
    return False


DJ_URI = "spotify:playlist:37i9dQZF1EYkqdzj48dyYq"  # Spotify's DJ, as its own app starts it
FILLER = {"the", "a", "an", "some", "me", "my", "for", "on", "of", "to", "please", "um", "uh", "erm", "like", "bit",
          "little", "play", "put", "can", "you", "i", "it", "this", "that", "song", "songs", "music", "track", "by",
          "and", "in", "with", "just", "something", "spotify", "c", "um", "mode"}
VAGUE = ("bangers", "vibes", "mix", "playlist", "chill", "hits", "music", "songs", "something", "anything")


def _words(text: str) -> list[str]:
    import unicodedata
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.findall(r"[a-z0-9]+", t)


def _vague(query: str) -> bool:
    return any(w in (query or "").lower() for w in VAGUE)


def _fits(item: dict, query: str) -> bool:
    """Does what Spotify found have any of their (real) words in it: its name, its artists or its album?"""
    want = [w for w in _words(query) if w not in FILLER and len(w) > 1]
    if not want:
        return True
    have = set(_words(item.get("name", "")))
    for a in item.get("artists") or []:
        have |= set(_words(a.get("name", "")))
    have |= set(_words((item.get("album") or {}).get("name", "")))
    have |= set(_words((item.get("owner") or {}).get("display_name", "")))
    squashed = "".join(_words(item.get("name", ""))) + "".join(_words(" ".join(a.get("name", "") for a in item.get("artists") or [])))
    return any(w in have or (len(w) >= 4 and w in squashed) for w in want)


def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum())


def _best(found: dict, query: str, kinds: list[str]) -> tuple[str, dict] | None:
    """Pick what to play. A name that matches exactly wins (so "Fred again" finds the artist
    "Fred again.."); otherwise the top song, or the top playlist for vague asks like "some bangers"."""
    q = query.lower()
    vague = any(w in q for w in ("some ", "bangers", "music", "songs", "vibes", "mix", "playlist", "chill", "hits"))
    exact = [k for k in ("artist", "track", "album", "playlist") if k in kinds]
    fallback = [k for k in (["playlist", "track", "artist", "album"] if vague else ["track", "artist", "album", "playlist"])
                if k in kinds]
    for k in exact:
        for item in ((found.get(k + "s") or {}).get("items") or []):
            if item and item.get("uri") and _norm(item.get("name")) == _norm(query):
                return k, item
    for k in fallback:
        items = [i for i in ((found.get(k + "s") or {}).get("items") or []) if i and i.get("uri")]
        if items:
            return k, items[0]
    return None
