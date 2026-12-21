"""A dictionary of Wells's own words (Plan S, phase 3a).

Buddy mishears the words in his life ("Epic" as "Ethic", a classmate's name as another) because the ears know English, not
him. Each night (and on start-up) this collects the words that matter to him: Spotify artists, tracks and playlists, the
music folder's playlists, contacts, school subjects, names in Buddy's memory and Buddy's own vocabulary ("DJ mode"). After
the speech-to-text, `Vocabulary.correct` looks at the words of a request ("play some ethic", "call hema") and swaps a word
that is nearly one of his own for it. Plain string matching on the Mac, nothing sent anywhere. The file stays in data/.

Careful by design: everyday words are never swapped, only a clear winner is used (no coin-tosses between two names), and
outside a request ("play ...", "call ...") the match must be much closer.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("buddy.vocab")

SLOT_RATIO = 0.65     # asking for something ("play ...", "call ..."): this close is enough
OPEN_RATIO = 0.80     # Buddy's own phrases ("DJ mode", "sci-fi mode"): almost the same phrase, anywhere
MAX_REQUEST_WORDS = 10  # a request is short: in longer talk only Buddy's own phrases and kept pairs are touched
LEAD_WITHIN = 4       # "can you play ...", "hey buddy, put on ...": the verb is among the first words...
SLOT_WORDS = 5        # ...and the name or title is in the few words after it
MARGIN = 0.08         # the best match must beat the next by this much, or it's a guess
MIN_LETTERS = 4       # shorter words are never swapped
MAX_FIXES = 2         # in one line

# Where a name or title is expected: after these come the words that may be one of his, and of which kind.
_MUSIC = ("artist", "track", "playlist", "buddy")
_PEOPLE = ("contact", "name")
LEADS = {"play": _MUSIC, "put": _MUSIC, "listen": _MUSIC, "queue": _MUSIC, "shuffle": _MUSIC,
         "call": _PEOPLE, "ring": _PEOPLE, "phone": _PEOPLE, "text": _PEOPLE, "message": _PEOPLE, "email": _PEOPLE,
         "have": ("subject",), "got": ("subject",)}

BUDDY_WORDS = ["DJ mode", "sci-fi mode", "quiet mode", "Spotify", "Sonnet", "Haiku"]

# The commonest English words (and words people use when asking for music), never swapped for something of his.
COMMON = set("""a about above after again all also always am an and any are around as ask at away back bad be because been before
being best better big bit both but by call came can cant come could day did do does doing done dont down each else end even ever
every feel few find first for from get give go going gone good got great had has have he her here hers him his home how i if in
into is it its just keep kind know last late later least left less let like little live long look lot love made make many may me
mean might more most much must my near need never new next nice no not now of off oh ok okay old on once one only or other our
out over own part per play please put quite really right same say see set she should show side since so some something somewhere
sometimes sound start still stop such sure take talk tell than thank thanks that the their them then there these they thing think
this those though time to too try turn two under until up us use very want was way we well went were what when where which while
who why will with without won would yes yet you your music song songs track tracks radio news random loud quiet quieter louder
volume loudest album artist band mix morning evening night today tomorrow tonight weather alarm timer minutes minute hour hours
second seconds seven eight nine ten five four three twelve eleven twenty thirty fifty hundred half quarter noon midnight""".split())

_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'\u2019-]*")


def letters(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def sounds(s: str) -> str:
    """The letters, spelt more like they sound, so "Linick" and "Lynnic" or "Katie" and "Katy" sit close together."""
    k = letters(s)
    for a, b in (("ph", "f"), ("ck", "k"), ("c", "k"), ("q", "k"), ("x", "ks"), ("z", "s"), ("y", "i"), ("gh", "")):
        k = k.replace(a, b)
    return re.sub(r"(.)\1+", r"\1", k)


@dataclass
class Word:
    text: str
    kind: str  # artist | track | playlist | contact | subject | name | buddy


class Vocabulary:
    def __init__(self):
        self.words: list[Word] = []
        self._seen: set[str] = set()
        self.built_at = 0.0

    # ---------- collecting ----------
    def add(self, text: str, kind: str) -> None:
        t = " ".join((text or "").split())
        key = letters(t)
        if len(key) < MIN_LETTERS or key in self._seen or key in COMMON:
            return
        self._seen.add(key)
        self.words.append(Word(t, kind))

    def add_many(self, texts, kind: str) -> None:
        for t in texts or []:
            self.add(str(t), kind)

    def add_taste(self, taste: dict) -> None:
        """What spotify_taste.json holds: top artists, top and liked tracks (with their artists), playlists."""
        self.add_many(taste.get("artists"), "artist")
        for key in ("top", "liked"):
            for t in taste.get(key) or []:
                self.add(t.get("name", ""), "track")
                for a in str(t.get("artist", "")).split(","):
                    self.add(a.strip(), "artist")
        self.add_many(taste.get("playlists"), "playlist")

    # ---------- keeping ----------
    def save(self, path) -> None:
        Path(path).write_text(json.dumps({"built_at": self.built_at or time.time(),
                                          "words": [[w.text, w.kind] for w in self.words]}, ensure_ascii=False))

    @classmethod
    def load(cls, path) -> "Vocabulary":
        v = cls()
        try:
            d = json.loads(Path(path).read_text())
            v.built_at = float(d.get("built_at", 0))
            for text, kind in d.get("words", []):
                v.add(text, kind)
        except (OSError, ValueError, TypeError):
            pass
        return v

    # ---------- using it ----------
    def correct(self, text: str) -> tuple[str, list[tuple[str, str]]]:
        """The line with any word that is nearly one of his own swapped for it. Returns (line, [(heard, meant), ...])."""
        if not self.words or not text:
            return text, []
        toks = [(m.start(), m.end(), m.group()) for m in _WORD.finditer(text)]
        lead = next((i for i, (_, _, w) in enumerate(toks[:LEAD_WITHIN + 2]) if w.lower() in LEADS), None)
        kinds = LEADS[toks[lead][2].lower()] if lead is not None else ()
        if len(toks) > MAX_REQUEST_WORDS:
            lead = None  # long talk is not a request
        edits: list[tuple[int, int, str, str]] = []
        used = [False] * len(toks)
        for n in (3, 2, 1):  # words that already are one of his, exactly ("DJ mode"), are left whole
            for i in range(len(toks) - n + 1):
                if self._joined(text, toks, i, n) and letters(" ".join(x[2] for x in toks[i:i + n])) in self._seen:
                    for j in range(i, i + n):
                        used[j] = True
        for n in (3, 2, 1):
            for i in range(len(toks) - n + 1):
                if any(used[i:i + n]) or not self._joined(text, toks, i, n):
                    continue
                gram = " ".join(t[2] for t in toks[i:i + n])
                key = letters(gram)
                if len(key) < MIN_LETTERS or all(letters(t[2]) in COMMON for t in toks[i:i + n]):
                    continue
                if n > 1 and (letters(toks[i][2]) in COMMON or letters(toks[i + n - 1][2]) in COMMON):
                    continue  # ("on the lantern": the "on" isn't part of the name)
                in_slot = lead is not None and lead < i <= lead + SLOT_WORDS
                if not in_slot and n < 2:
                    continue  # (Buddy's own phrases are only fixed when the whole phrase is there)
                hit = self._best(key, SLOT_RATIO if in_slot else OPEN_RATIO, in_slot, kinds)
                if hit is None:
                    continue
                if hit.lower().startswith("the ") and i > 0 and toks[i - 1][2].lower() == "the" and n == 1:
                    hit = hit[4:]  # "put on the lantern" -> "put on the Lanterns", not "the The Lanterns"
                edits.append((toks[i][0], toks[i + n - 1][1], gram, hit))
                for j in range(i, i + n):
                    used[j] = True
        edits.sort()
        edits = edits[:MAX_FIXES]
        for a, b, _, new in reversed(edits):
            text = text[:a] + new + text[b:]
        return text, [(g, m) for _, _, g, m in edits]

    @staticmethod
    def _joined(text: str, toks, i: int, n: int) -> bool:
        return all(text[toks[j][1]:toks[j + 1][0]].strip() == "" for j in range(i, i + n - 1))

    def _best(self, key: str, need: float, in_slot: bool = True, kinds: tuple = ()) -> str | None:
        exact = key
        key = sounds(key)
        scored = []
        for w in self.words:
            if not in_slot and (w.kind != "buddy" or len(w.text.split()) < 2):
                continue  # outside a request only Buddy's own phrases ("sci-fi mode") are fixed
            if in_slot and w.kind not in kinds:
                continue
            wk = letters(w.text)
            if wk.startswith("the") and len(wk) > 6:
                wk = wk[3:]  # "The Lanterns" is also asked for as "Lanterns"
            wk = sounds(wk)
            if in_slot and (abs(len(key) - len(wk)) > 2 or key[0] != wk[0]):
                continue  # it has to look like it: about the same length, and starting the same way
            if exact == letters(w.text):
                return None  # already exactly his word
            if len(key) > len(wk) and key.startswith(wk) and len(wk) <= 6 and " " not in w.text:
                return None  # a short word of his plus an ending ("jazzy" after Jazz) is probably just the English word
            scored.append((difflib.SequenceMatcher(None, key, wk).ratio(), w.text))
        scored.sort(reverse=True)
        if not scored or scored[0][0] < need:
            return None
        if in_slot and key[-1] != sounds(scored[0][1])[-1] and scored[0][0] < 0.75:
            return None  # a different ending needs a closer match overall
        if len(scored) > 1 and scored[0][0] - scored[1][0] < MARGIN:
            return None  # two of his words fit about equally well: that's a guess
        return scored[0][1]


def _timetable_subjects(path: Path) -> list[str]:
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    out: list[str] = []
    for week in (d.get("weeks") or {}).values():
        for day in week.values():
            for x in day:
                out.append(x if isinstance(x, str) else x.get("subject", ""))
    return out


_NAME = re.compile(r"(?<![.!?]\s)(?<!^)\b([A-Z][a-z]{3,})\b")


def build(hub) -> Vocabulary:
    """Collect everything (see the top of this file) and save it as data/vocab.json."""
    d = hub.settings.data_dir
    v = Vocabulary()
    try:
        v.add_taste(json.loads((d / "spotify_taste.json").read_text()))
    except (OSError, ValueError):
        pass
    v.add_many(_timetable_subjects(d / "timetable.json"), "subject")
    try:
        v.add_many([c.name for c in hub.contacts.list()], "contact")
    except Exception:  # noqa: BLE001
        log.debug("no contacts for the dictionary", exc_info=True)
    try:
        for m in hub.memory.list():  # names in what Buddy remembers (family, places): capitalised words
            for name in _NAME.findall(m.text):
                v.add(name, "name")
    except Exception:  # noqa: BLE001
        log.debug("no memory for the dictionary", exc_info=True)
    try:
        v.add_many(list(hub.music.library.playlists()), "playlist")
    except Exception:  # noqa: BLE001
        log.debug("no music folder for the dictionary", exc_info=True)
    v.add_many(BUDDY_WORDS, "buddy")
    v.built_at = time.time()
    try:
        v.save(d / "vocab.json")
    except OSError:
        log.warning("couldn't save the dictionary", exc_info=True)
    log.info("dictionary: %d words", len(v.words))
    return v
