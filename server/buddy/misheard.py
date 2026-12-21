"""What Buddy misheard, and what Wells meant (Plan S, phases 3b and 3c).

When he corrects Buddy ("No, I said Epic" after "play some ethic"), the pair (heard -> meant) is kept in
data/misheard.json and applied to every later line before Buddy works out what was asked. There's a page (/misheard) to
delete a pair that turns out wrong. And the correction itself redoes the turn: the wrong turn is taken back out of the
conversation, and the corrected request is done in its place.

Plain text matching on the Mac; the file stays in data/ and never goes in the repo.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from . import intents

log = logging.getLogger("buddy.misheard")

SIMILAR = 0.40  # a correction must sound at least this much like some part of the line it corrects
MAX_MEANT_WORDS = 6
STOP = {"play", "put", "on", "some", "please", "spotify", "the", "a", "my", "me", "can", "you", "to", "for", "of", "from",
        "and", "then", "just", "now", "up", "it"}
VERBS = {"play", "call", "text", "message", "set", "turn", "put", "what", "what's", "whats", "remind", "tell", "open",
         "ring", "shuffle", "skip", "stop", "start", "show", "switch", "do", "how", "who", "when", "where", "is", "are"}
NOT_MEANT = {"fine", "ok", "okay", "good", "alright", "right", "not", "this", "that", "just", "all", "nothing",
             "nothing,", "easy", "cool", "great", "sorry", "no", "yes", "fine."}

_NO = re.compile(r"^(?:no|nope|nah|wrong)\b[\s,.!-]*(?P<rest>.*)$", re.I)
_SAID = re.compile(r"^(?:i\s+(?:said|meant|wanted|asked for|want|mean|was after|was asking for)|it'?s|its|it was|i'?d like)\s+"
                   r"(?P<m>.+)$", re.I)
_I_SAID = re.compile(r"^i\s+(?:said|meant|asked for)\s+(?P<m>.+?)(?:[\s,]+not\s+.+)?$", re.I)
_NOT_THAT = re.compile(r"^not that[\s,.!-]+(?P<m>.+)$", re.I)
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'\u2019-]*")


def letters(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def parse_correction(text: str) -> str | None:
    """"No, I said Epic" -> "Epic". None when the line isn't a correction. (Whether there was something to correct is
    checked by `redo_text`: a correction that matches nothing in the line before is left to be answered as it stands.)"""
    t = intents.strip_wake((text or "").strip()).strip().rstrip(".!?, ").strip()
    if not t:
        return None
    m = None
    n = _NO.match(t)
    if n and n.group("rest"):
        s = _SAID.match(n.group("rest"))
        m = s.group("m") if s else None
    if m is None:
        a = _NOT_THAT.match(t)
        m = a.group("m") if a else None
    if m is None:
        i = _I_SAID.match(t)
        if i and (re.search(r"[\s,]not\s", t, re.I) or len(i.group("m").split()) <= 3):
            first = i.group("m").split()[0].lower()
            if first not in ("to", "that", "it", "he", "she", "we", "they", "i", "you", "hello", "hi", "goodbye", "yes", "no"):
                m = i.group("m")
    if not m:
        return None
    m = m.strip().rstrip(".!?, ").strip()
    words = m.split()
    if not words or len(words) > MAX_MEANT_WORDS or words[0].lower() in NOT_MEANT or words[0].lower() == "to":
        return None
    return m


def _tokens(text: str):
    return [(mm.start(), mm.end(), mm.group()) for mm in _WORD.finditer(text)]


def redo_text(prev: str, meant: str) -> tuple[str | None, tuple[str, str] | None]:
    """The line before ("play django on spotify") and what he says he meant ("DJ mode"): the corrected line
    ("play DJ mode on spotify") and the pair to remember (("django", "DJ mode")). (None, None) when nothing in the line
    sounds anything like what he says he meant."""
    prev, meant = (prev or "").strip(), (meant or "").strip()
    if not prev or not meant:
        return None, None
    pt, mt = _tokens(prev), _tokens(meant)
    if not pt or not mt:
        return None, None
    # the whole request said again, with the wrong word put right
    if mt[0][2].lower() in VERBS and len(mt) >= 2 and pt[0][2].lower() == mt[0][2].lower():
        a, b = [t[2].lower() for t in pt], [t[2].lower() for t in mt]
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b).get_opcodes():
            if tag == "replace" and i2 - i1 <= 3 and j2 - j1 <= 3:
                return meant, (" ".join(a[i1:i2]), " ".join(t[2] for t in mt[j1:j2]))
        return meant, None
    # only the right word or name: find the part of the line it sounds most like
    key = letters(meant)
    best = None
    for n in range(min(len(pt), len(mt) + 1), 0, -1):
        for i in range(len(pt) - n + 1):
            gram = [t[2].lower() for t in pt[i:i + n]]
            if all(w in STOP for w in gram) or letters(" ".join(gram)) == key:
                continue
            ratio = difflib.SequenceMatcher(None, letters(" ".join(gram)), key).ratio()
            if ratio >= SIMILAR and (best is None or ratio > best[0] + 1e-9):
                best = (ratio, i, n, " ".join(gram))
    if best is None:
        return None, None
    _, i, n, gram = best
    new = prev[:pt[i][0]] + meant + prev[pt[i + n - 1][1]:]
    return new, (gram, meant)


@dataclass
class Pair:
    id: str
    heard: str
    meant: str
    count: int = 1
    first: float = 0.0
    last: float = 0.0


class MisheardStore:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.pairs: list[Pair] = []
        try:
            for p in json.loads(self.path.read_text()).get("pairs", []):
                self.pairs.append(Pair(**p))
        except (OSError, ValueError, TypeError):
            self.pairs = []

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps({"pairs": [asdict(p) for p in self.pairs]}, ensure_ascii=False, indent=1))
        except OSError:
            log.warning("couldn't save the misheard list", exc_info=True)

    def learn(self, heard: str, meant: str) -> None:
        heard, meant = " ".join((heard or "").lower().split()), " ".join((meant or "").split())
        if not heard or not meant or letters(heard) == letters(meant):
            return
        with self._lock:
            now = time.time()
            for p in self.pairs:
                if p.heard == heard:
                    p.meant, p.count, p.last = meant, p.count + 1, now
                    break
            else:
                self.pairs.append(Pair(hashlib.sha1(heard.encode()).hexdigest()[:8], heard, meant, 1, now, now))
            self._save()

    def apply(self, text: str) -> tuple[str, list[str]]:
        """The line with every kept pair put right (whole words only). Returns (line, [what was heard, ...])."""
        done = []
        for p in sorted(self.pairs, key=lambda p: -len(p.heard)):
            new = re.sub(rf"(?<![A-Za-z0-9']){re.escape(p.heard)}(?![A-Za-z0-9'])", p.meant, text, flags=re.I)
            if new != text:
                text = new
                done.append(p.heard)
        return text, done

    def delete(self, pid: str) -> bool:
        with self._lock:
            n = len(self.pairs)
            self.pairs = [p for p in self.pairs if p.id != pid]
            if len(self.pairs) != n:
                self._save()
                return True
            return False
