"""Which of Spotify's search results did they ask for? (22 Dec 2026)

Wells: "I ask it for a song and then it plays some random song that has something related in the name." On Spotify's real
answers the old rules did that for most famous songs: "play Hello" started an unknown band called Hello, "Gravity by John
Mayer" a stranger's playlist of that name, and one shared word was enough to count as a match.

The rules now:
- a song plays only if its TITLE is what was said (a slip of the ear is allowed, a shared word isn't) and, when an artist
  was named, it's by them;
- an artist, album or playlist plays when that's what the words name, and never beats the famous song of the same name;
- karaoke, covers, remixes and live versions only when asked for;
- otherwise nothing plays, and Buddy says so.
Spotify stopped sending how popular a song is (Feb 2026), but its own order still puts the famous one first.

Pure functions: nothing here goes online.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

GENRES = {"jazz", "rap", "pop", "rock", "indie", "lofi", "techno", "house", "classical", "metal", "punk", "soul", "funk",
          "disco", "reggae", "country", "blues", "folk", "grime", "drill", "garage", "edm", "dubstep", "rnb", "trap",
          "ambient", "acoustic", "piano", "hiphop", "phonk", "christmas"}
LISTS = {"bangers", "vibes", "mix", "mixes", "playlist", "chill", "hits", "music", "songs", "tunes", "something", "anything",
         "beats", "classics", "anthems"}
_OTHER = re.compile(r"\b(live|remix|rmx|mix|karaoke|instrumental|cover|covers|covered|acoustic|sped|slowed|reverb|tribute|"
                    r"nightcore|parody|demo|8d|melody|shortened|lullaby|mashup|orchestral|a ?cappella|sessions?|"
                    r"originally|popular|house|techno|bootleg|edit|rework|reimagined)\b")
_FINE = re.compile(r"\b(radio edit|single version|album version|original (?:version|mix)|extended mix|single edit|"
                   r"\d{4} (?:mix|version)|taylor'?s version)\b")
_LEAD = re.compile(r"^(?:(?:the|a|that) (?:song|track|tune|album|artist|band) )?(?:(?:called|named|by) )?(?=.)")
_SOME = re.compile(r"^(?:some|a bit of|a little|a few|me|us|my)\s+")  # (but "Some Nights", "A Little Respect" are songs)
_TAIL = re.compile(r"\s+(?:please|for me)$")
_NOUN = re.compile(r"\s+(?:the )?(?:song|track|tune|album)$")  # (but "The Happy Song" is one)


def plain(text: str) -> str:
    """Lower case, no accents, no punctuation, "&" as "and"."""
    t = unicodedata.normalize("NFKD", (text or "").replace("&", " and ").replace("\u2019", "'"))
    t = "".join(c for c in t if not unicodedata.combining(c)).lower().replace("'", "")
    t = re.sub(r"\bmister\b", "mr", t)
    return " ".join("".join(c if c.isalnum() else " " for c in t).split())


def squash(text: str) -> str:
    """For comparing names: one run of letters, without a leading "the" or "a"."""
    return re.sub(r"^(?:the|a|an) (?=.)", "", plain(text)).replace(" ", "")


def core(name: str) -> str:
    """A title without its trimmings: "Dreams - 2004 Remaster", "Happy (From ...)" -> "Dreams", "Happy"."""
    cut = re.sub(r"\s*[\(\[].*?[\)\]]", "", name or "")
    cut = re.split(r"\s+-\s+|\s+(?:feat|ft)\.?\s", cut)[0].strip()
    return cut or (name or "")


def _sound(text: str) -> str:
    """Roughly how a name sounds, so "Linux" can be Lynnic: its consonants, alike ones together."""
    t = squash(text)
    for a, b in (("ph", "f"), ("ck", "k"), ("x", "ks"), ("q", "k"), ("c", "k"), ("z", "s")):
        t = t.replace(a, b)
    t = re.sub(r"[aeiouyhw]", "", t[1:]) if t[:1] not in "aeiou" else t[1:]
    first = squash(text)[:1]
    return re.sub(r"(.)\1+", r"\1", first + t)


def alike(a: str, b: str) -> float:
    a, b = squash(a), squash(b)
    if not a or not b:
        return 0.0
    return 1.0 if a == b else SequenceMatcher(None, a, b).ratio()


def title_match(said: str, name: str) -> float:
    """1 = that's its title; 0.9 = heard slightly wrong; 0.8 = most of a longer title; 0 = only related."""
    best = 0.0
    for n in {name or "", core(name)}:
        r = alike(said, n)
        if r == 1.0:
            return 1.0
        if r >= 0.86 and len(squash(said)) >= 6:
            best = max(best, 0.9)
        s, t = plain(said), plain(n)
        if s and len(s.split()) >= 2 and f" {s} " in f" {t} " and len(s) >= 0.55 * len(t):
            best = max(best, 0.8)
    return best


def artist_match(said: str, item: dict, loose: bool = False) -> bool:
    """Is one of its artists the one named? `loose` (only once the title is right) also takes one that sounds alike."""
    want = plain(said)
    for a in item.get("artists") or []:
        name = (a or {}).get("name") or ""
        have = plain(name)
        if not have:
            continue
        if alike(want, have) >= 0.84 or (len(want) >= 4 and f" {want} " in f" {have} "):
            return True
        if squash(name) in {squash(p) for p in re.split(r"\band\b|\bfeaturing\b|\bfeat\b|\bft\b|\bwith\b", want)}:
            return True  # "Post Malone and Swae Lee"
        if loose and len(_sound(want)) >= 3 and len(_sound(have)) >= 3 and \
                SequenceMatcher(None, _sound(want), _sound(have)).ratio() >= 0.8:
            return True
    return False


def other_version(item: dict) -> bool:
    """A karaoke, cover, remix or live take rather than the song itself."""
    extra = plain((item.get("name") or "")[len(core(item.get("name") or "")):])
    who = plain(" ".join((a or {}).get("name") or "" for a in item.get("artists") or []))
    return bool(_OTHER.search(_FINE.sub("", extra)) or re.search(r"\b(karaoke|tribute|covers|lullaby|originally)\b", who))


def said_version(query: str) -> bool:
    return bool(_OTHER.search(plain(query)))


@dataclass
class Ask:
    """What they said, taken apart: every way it could be a title, or a title and an artist."""
    query: str
    ways: list[tuple[str, str]] = field(default_factory=list)
    search: str = ""  # the words to look for
    title: str = ""  # with `artist`: the title alone
    artist: str = ""  # named with "by"


def ask(query: str) -> Ask:
    q = " ".join((query or "").lower().split())
    q = _TAIL.sub("", _LEAD.sub("", q)) or q
    out = Ask(q, [(q, "")], search=q)
    for trim in (_SOME, _NOUN):
        short = trim.sub("", q)
        if short and short != q:
            out.ways.append((short, ""))
            if trim is _SOME and vague(q):
                out.search = short
    for m in reversed(list(re.finditer(r"\s+by\s+", q))):
        title, artist = _NOUN.sub("", q[:m.start()]), q[m.end():]
        if title and artist:
            out.title, out.artist = out.title or title, out.artist or artist
            out.ways.append((title, artist))
    return out


def vague(query: str) -> bool:
    """A mood, a style or "some ...": a playlist will do ("chill study music", "some jazz"), not a song of that name."""
    words = plain(query).split()
    if not words or " by " in f" {plain(query)} ":
        return False
    if set(words) & {"the", "of", "is", "to", "and", "in", "you", "i", "me", "it", "a"} - ({"a", "me"} if words[0] in ("a", "me")
                                                                                            else set()):
        return False  # "The Sound of Music", "I Love Your Songs": a name, not a style
    return bool(set(words) & LISTS) or set(words) - {"some"} <= (GENRES | {"hip", "hop", "lo", "fi", "my", "old"})


def _items(found: dict, kind: str) -> list[dict]:
    return [i for i in ((found or {}).get(kind + "s") or {}).get("items") or [] if i and i.get("uri")]


def match_song(a: Ask, item: dict, known: bool = False) -> float:
    """How well this track is what they asked for (0 = it isn't)."""
    name, best = item.get("name") or "", 0.0
    for title, artist in a.ways:
        m = title_match(title, name)
        if not m and said_version(title):  # "gravity live"
            m = title_match(_OTHER.sub("", plain(title)), name) if other_version(item) else 0.0
        if m and artist and not artist_match(artist, item, loose=m >= 0.9):
            m = 0.0 if not (known and m == 1.0 and _near(artist, item)) else 0.9
        best = max(best, m)
    if not best and not a.artist:  # "dreams fleetwood mac": the title, then who it's by (or the other way round)
        words = plain(a.query).split()
        for cut in range(1, len(words)):
            for title, artist in ((words[:cut], words[cut:]), (words[cut:], words[:cut])):
                if title_match(" ".join(title), name) >= 0.9 and artist_match(" ".join(artist), item):
                    best = 0.95
    return best


def _near(said: str, item: dict) -> bool:
    """A name the ears could have mangled into what was heard, for an artist they listen to."""
    return any(SequenceMatcher(None, _sound(said), _sound((a or {}).get("name") or "")).ratio() >= 0.6
               for a in item.get("artists") or [])


def songs(found: dict, a: Ask, known=lambda item: False) -> list[dict]:
    """The tracks that really are what was asked for, best matches only, in Spotify's own order."""
    scored = [(match_song(a, i, known(i)), i) for i in _items(found, "track")]
    scored = [(m, i) for m, i in scored if m > 0]
    named_so = any(m >= 0.9 and not other_version(i) and said_version(core(i.get("name") or "")) for m, i in scored)
    if not said_version(a.query) or named_so:  # ("Live Forever" is its name, not a live version)
        usual = [(m, i) for m, i in scored if not other_version(i)]
        if usual:
            scored = usual
        elif not a.artist:
            # Only covers and remixes came back. (With the artist named, their own live take is still theirs.)
            scored = [(m, i) for m, i in scored if known(i)]
    else:
        scored = [(m, i) for m, i in scored if other_version(i)] or scored
    top = max((m for m, _ in scored), default=0)
    return [i for m, i in scored if m >= top - 0.06]


def best(found: dict, query: str, kinds: list[str], known=lambda item: False) -> tuple[str, list[dict]] | None:
    """(what kind of thing, the ones it could be), or None if nothing found is what they asked for."""
    a = ask(query)
    tracks = songs(found, a, known) if "track" in kinds else []
    first = next(iter(_items(found, "track")), None)
    artists = [i for i in _items(found, "artist") if "artist" in kinds and any(alike(t, i.get("name")) == 1.0 for t, by in a.ways if not by)]
    lead = next(iter(_items(found, "artist")), None) if "artist" in kinds else None
    if lead and not artists[:1] == [lead] and alike(a.query, lead["name"]) >= 0.9 and first and artist_match(lead["name"], first):
        artists = [lead] + artists  # "the weekend": The Weeknd, not a stranger who spells it that way
    albums = [i for i in _items(found, "album") if "album" in kinds and any(
        title_match(t, i.get("name")) >= 0.9 and (not by or artist_match(by, i, loose=True)) for t, by in a.ways)]
    if not said_version(query):
        albums = [i for i in albums if not other_version(i)] or albums
    lists = _items(found, "playlist") if "playlist" in kinds else []
    exact = [t for t in tracks if match_song(a, t, known(t)) >= 0.9]
    by_them = bool(artists) and first is not None and first not in exact and any(
        alike(artists[0]["name"], (x or {}).get("name") or "") == 1.0 for x in first.get("artists") or [])
    if len(kinds) > 1 and vague(query) and lists and not by_them and not (artists and known(artists[0])):
        return "playlist", lists
    if artists:
        if known(artists[0]) or not exact or by_them:
            return "artist", artists
    if albums and (not exact or (first is not None and first not in exact
                                 and title_match(a.query, (first.get("album") or {}).get("name") or "") == 1.0)):
        if not tracks or not exact:
            strong = [i for i in albums if any(
                title_match(t, i.get("name")) == 1.0 for t, _ in a.ways)]
            if strong or not tracks:
                return "album", strong or albums
        else:
            return "album", albums
    if tracks:
        return "track", tracks
    if "artist" in kinds:
        near = [i for i in _items(found, "artist") if alike(a.query, i.get("name")) >= 0.84
                or (len(a.query) >= 5 and _sound(a.query) == _sound(i.get("name")) and len(_sound(a.query)) >= 3)]
        if near:
            return "artist", near
    if "track" in kinds and len(kinds) > 1:  # an artist Spotify only showed songs by
        theirs = [t for t in _items(found, "track") if artist_match(a.query, t) and
                  any(alike(a.query, x.get("name")) == 1.0 for x in t.get("artists") or [])]
        if theirs:
            return "track", theirs
    if lists and (vague(query) or kinds == ["playlist"]):
        return "playlist", lists
    named = [i for i in lists if alike(a.query, i.get("name")) == 1.0]
    return ("playlist", named) if named else None


def second(chosen: dict, tracks: list[dict], found: dict) -> dict | None:
    """Another famous song of the same name ("Dreams": The Cranberries or Fleetwood Mac?). Famous = Spotify lists its
    artist too for those words, so an unknown band with the same title is never asked about."""
    famous = [squash(i.get("name") or "") for i in _items(found, "artist")][:3]

    def who(i):
        return {squash((a or {}).get("name") or "") for a in i.get("artists") or []}
    if not who(chosen) & set(famous):
        return None
    for i in tracks[:5]:
        if not who(i) & who(chosen) and who(i) & set(famous) and squash(core(i["name"])) == squash(core(chosen["name"])) \
                and not who(i) & {squash(core(i["name"]))}:
            return i
    return None
