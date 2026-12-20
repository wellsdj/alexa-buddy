"""Spotify's controls: "play my Jazz playlist on Spotify", pause, skip, "what's this song?" (back, Dec 2026).

The sound comes through Buddy's own speaker (spotify_speaker.py, librespot, which shows up in Spotify as "Buddy");
this file tells Spotify what to play on it, using Spotify's Web API. You make a free Spotify app once
(developer.spotify.com), its Client ID goes in Buddy's settings (spotify_client_id), and you sign in once at
http://127.0.0.1:8000/spotify/login. That uses Spotify's PKCE login, so there's no client secret, and only a refresh
token is kept (in data/spotify.json, readable only by you). Needs Spotify Premium.
Without it the speaker still works: pick "Buddy" in the Spotify app, and "stop", "off" and "pause" work by voice.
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
import urllib.parse

import httpx

from .config import Settings

log = logging.getLogger("buddy.spotify")

AUTH = "https://accounts.spotify.com/authorize"
TOKEN = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
SCOPES = ("user-read-playback-state user-modify-playback-state user-read-currently-playing user-read-private "
          "user-top-read playlist-read-private playlist-read-collaborative user-library-read")


class SpotifyError(Exception):
    pass


class Spotify:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0))
        self.path = settings.data_dir / "spotify.json"
        self.state = self._load()
        self._verifier: dict[str, str] = {}  # login "state" -> PKCE verifier
        self.speaker = None  # spotify_speaker.SpotifySpeaker: the "Buddy" speaker everything plays on
        self._lists: list[dict] = []
        self._lists_at = 0.0
        self.taste_path = settings.data_dir / "spotify_taste.json"
        try:
            self.taste = json.loads(self.taste_path.read_text())  # what they listen to most, kept a day
        except (OSError, ValueError):
            self.taste = {}
        self._tasting = False
        self.last_device = ""
        self.last_error = ""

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
            raise SpotifyError(f"Spotify error {r.status_code}: {msg or reason}")
        return r.json()

    # ---------- devices ----------
    async def devices(self) -> list[dict]:
        return ((await self._api("GET", "/me/player/devices")) or {}).get("devices", [])

    async def _pick_device(self) -> dict | None:
        """Buddy's own speaker (by its name). Never another device: "play X" means on the radio."""
        devs = [d for d in await self.devices() if not d.get("is_restricted")]
        want = (self.speaker.name if self.speaker else self.settings["assistant_name"] or "Buddy").strip().lower()
        for d in devs:
            if (d.get("name") or "").strip().lower() == want:
                return d
        raise SpotifyError(self._speaker_missing())

    def _speaker_missing(self) -> str:
        """Buddy's own speaker isn't in Spotify's list: say why."""
        sp = self.speaker
        if sp is None or not sp.binary:
            return "My Spotify speaker isn't installed on the Mac yet."
        if not sp.signed_in:
            return "My Spotify speaker needs signing in to Spotify, just once, on the Mac."
        if not sp.running:
            return "My Spotify speaker is switched off at the moment. Restarting Buddy on the Mac should bring it back."
        return (f"Spotify can't see my speaker yet. Just once: open Spotify, tap the speakers icon and pick "
                f"{sp.name}, then ask me again.")

    async def _ready_device(self) -> dict:
        """Make sure a device is ready to play: choose it and hand playback to it if it isn't active."""
        d = await self._pick_device()
        if not d:
            raise SpotifyError(self._speaker_missing())
        if not d.get("is_active"):
            try:
                await self._api("PUT", "/me/player", json={"device_ids": [d["id"]], "play": False})
            except SpotifyError as e:
                log.info("couldn't hand playback to %s: %s", d.get("name"), e)
        self.last_device = d.get("name", "")
        return d

    async def _with_device(self, method: str, path: str, **kw):
        """Run a player command on the chosen device (picking and waking one if needed)."""
        d = await self._ready_device()
        sep = "&" if "?" in path else "?"
        try:
            return await self._api(method, f"{path}{sep}device_id={d['id']}", **kw)
        except SpotifyError as e:
            if str(e) != "NO_DEVICE":
                raise
            raise SpotifyError(f"Spotify on {d.get('name', 'that device')} isn't answering. Give the app a tap "
                               "to wake it up, then ask me again.") from e

    async def _is_playing(self, tries: int = 4) -> bool:
        for _ in range(tries):
            await asyncio.sleep(0.8)
            try:
                st = await self._api("GET", "/me/player")
            except SpotifyError:
                continue
            if st and st.get("is_playing"):
                return True
        return False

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
        own = await self._own_playlist(query) if kind in ("", "playlist") else None
        if own:  # one of their own playlists comes first ("play my jazz playlist")
            await self._with_device("PUT", "/me/player/play", json={"context_uri": own["uri"]})
            return f"Playing your {own['name']} playlist." if await self._is_playing() else self._not_started()
        self.refresh_taste_soon()
        known = self.known_track(query) if kind in ("", "track") else None
        if known:  # a song they love, by its name ("play Gravity"): theirs, not a stranger's cover
            await self._with_device("PUT", "/me/player/play", json={"uris": [known["uri"]]})
            if await self._is_playing():
                return f"Playing {known['name']} by {known['artist']} on Spotify."
            return self._not_started()
        kinds = [kind] if kind in ("track", "artist", "album", "playlist") else ["track", "artist", "playlist"]
        search = re.sub(r"^(some|a bit of|a little|a few|me)\s+", "", query.lower()) or query
        found = await self._api("GET", "/search", params={"q": search, "type": ",".join(kinds), "limit": 10})
        pick = _best(self._known_first(found or {}), query, kinds)
        if not pick:
            return f"I couldn't find {query} on Spotify."
        item_kind, item = pick
        body = {"uris": [item["uri"]]} if item_kind == "track" else {"context_uri": item["uri"]}
        try:
            await self._with_device("PUT", "/me/player/play", json=body)
            started = await self._is_playing()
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
        where = " on Spotify"
        if item_kind == "track":
            artists = ", ".join(a["name"] for a in item.get("artists", [])[:2])
            return f"Playing {item['name']} by {artists}{where}." if artists else f"Playing {item['name']}{where}."
        if item_kind == "mix":
            return f"Here's some {item['name']}{where}."
        return f"Playing {item['name']}{where}."

    async def my_playlists(self) -> list[dict]:
        """Their own (and followed) playlists, kept for five minutes."""
        if time.time() - self._lists_at < 300 and self._lists:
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
            self.taste = {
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
        """"Play some music": your own most-played songs, shuffled; else carry on what was last on."""
        try:
            uris = []
            for offset in (0, 10, 20):  # small pages: Spotify's limits for apps like Buddy are tight now
                top = await self._api("GET", "/me/top/tracks", params={"limit": 10, "offset": offset,
                                                                       "time_range": "medium_term"})
                uris += [t["uri"] for t in (top or {}).get("items", []) if t and t.get("uri")]
        except SpotifyError:
            uris = []  # older login without that permission: reconnect Spotify to get it
        if uris:
            import random
            random.shuffle(uris)
            await self._with_device("PUT", "/me/player/play", json={"uris": uris})
            if await self._is_playing():
                return "Here's a mix of your favourites on Spotify."
            return self._not_started()
        await self._with_device("PUT", "/me/player/play")
        return "Carrying on where you left off." if await self._is_playing() else self._not_started()

    def _not_started(self) -> str:
        return "I asked Spotify to play it, but it hasn't started. Give it another go in a moment?"

    async def pause(self) -> str:
        await self._with_device("PUT", "/me/player/pause")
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
        artists = ", ".join(a["name"] for a in item.get("artists", [])[:2])
        return f"This is {item['name']} by {artists}." if artists else f"This is {item['name']}."


LIKED = {"likedsongs", "likes", "likedmusic", "favouritesongs", "savedsongs", "likedones"}
GENERIC = {"music", "somemusic", "something", "anything", "asong", "somesongs", "songs", "tunes", "sometunes",
           "somethinggood", "mymusic", "mysongs", "myfavourites", "myfavorites", "somethingnice", "atune"}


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
