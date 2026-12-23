"""Looking something up, and then changing your mind about what you want (23 Dec 2026).

"Find a crazy golf place." "Puttshack." "No, one in more central London." Buddy answered the second line out of what it had found
for the first one, four times in one chat, until he told it to look again. Now a line that changes what's being looked for means a
new search, with everything he has asked for so far in it, and Buddy can't answer until that search has run.

What was found is kept too, so "how many holes is that?" and "what was the first one?" are about the thing just looked up. In memory
only, nothing here asks Claude anything, and there are no times in what Claude is told (a head start must ask the very same thing)."""
from __future__ import annotations

import re
import time

from . import intents, wanted

KEEP_S = 6 * 60   # since anything was last said about it
MOST_LINES = 8
FOUND_CHARS = 1400

_N = r"(?:\d+|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|eighteen|twenty)"
_THING = r"(?:one|ones|something|somewhere|some|any|anything|anywhere|place|places)"
_OTHER = (r"(?:else|cheaper|closer|nearer|better|bigger|smaller|quieter|nicer|newer|posher|different|similar|further|more \w+|less \w+|"
          r"(?:a (?:bit|little) )?(?:more|less)|with|without|in|near|around|under|over|for|that|which)")
_CHANGES = re.compile(
    r"\b(?:look|search|check|try)\b(?: \w+){0,2} (?:again|deeper|harder|properly|further|elsewhere|somewhere else|wider)\b|"
    r"\b(?:dig|go) deeper\b|\bkeep looking\b|"
    rf"\bfind\b(?: me| us)?(?: \w+){{0,2}} (?:a|an|another|{_THING})\b|"
    rf"\b(?:is|are) there (?:\w+ )?(?:another|other|{_THING})\b|"
    rf"\b(?:want|wanted|need|prefer|after|rather(?: have)?|would like|i'd like|looking for)\b(?: \w+){{0,3}} (?:{_THING} (?:\w+ )?{_OTHER}|more than|less than|at least|under|over|cheaper|closer|nearer|bigger|better)\b|"
    rf"\b{_THING} (?:that'?s |thats |which is |a bit |a little |even |much |like )*(?:else|cheaper|closer|nearer|better|bigger|smaller|quieter|nicer|newer|different|similar|more|less)\b|"
    rf"\bat least {_N}\b|\bmore than {_N}\b|\b(?:nothing|not) (?:in|near|around|under|over|so) \w+|"
    r"\b(?:what|how) about (?:one |ones |somewhere |something )?(?:in|near|around|under|for|with)\b|"
    r"\bi (?:don'?t|do not) want (?:the |that |a |an |it |one )", re.I)
# About what was found, not for something new: answered from what's there.
_ABOUT = re.compile(r"^\W*(?:(?:um+|uh+|er+m?|so|and|okay|ok|well|sorry|wait|buddy|hey buddy)\b\W*)*(?:how (?:many|much|big|far|long|old)|what(?:'s| is| was| were|'s it) (?:it|that|the|its|their)\b|"
                    r"which (?:one|was)|where(?:'s| is) (?:it|that)|is (?:it|that)\b|does (?:it|that)\b|what did you)", re.I)
_DEEPER = re.compile(r"\b(?:deeper|harder|again|properly|further|keep looking|really look|more thorough\w*)\b", re.I)
_PLAIN = set("best good great nice top find near nearby around london richmond central reviews review price prices cost costs open opening times "
             "today tomorrow place places venue venues with without that than more most less least and the for from not like better cheap "
             "cheaper current latest recent year uk".split())


def _words(text: str) -> set[str]:
    return {w.rstrip("s") for w in re.findall(r"[a-z]{3,}", (text or "").lower()) if w not in _PLAIN}


def deeper(text: str) -> bool:
    return bool(_DEEPER.search(text or ""))


class Research:
    def __init__(self):
        self.clear()

    def clear(self) -> None:
        self.asked: list[str] = []    # his lines about it, in order
        self.queries: list[str] = []
        self.found = ""               # what the last look-up came back with
        self.said: list[str] = []     # what Buddy told him each time
        self.t = 0.0

    def live(self) -> bool:
        return bool(self.asked) and time.time() - self.t < KEEP_S

    def changes(self, text: str) -> bool:
        """Does this line change what's being looked for, so that only a new search can answer it?"""
        said = re.sub(r"\bone (?:more|last)\b", "", intents.strip_wake(text or "").strip(), flags=re.I)  # ("say that one more time")
        if not self.live() or _ABOUT.match(said) or wanted.kind_of(said) not in ("", "search"):
            return False
        return bool(_CHANGES.search(said))

    def full_query(self, query: str, text: str) -> str:
        """The search, with everything he has said he wants, so nothing gets lost ("not in Shoreditch") on the third go."""
        if not self._same_thing(query):
            return query
        before = [a for a in self.asked if a != text]
        return (f"{query}\n\nWhat they have asked for so far, oldest first. All of it still counts unless a later line changes it:\n"
                + "\n".join(f"- {a}" for a in [*before, text])
                + ("\nAlready suggested to them: " + " / ".join(self.said[-3:]) if self.said else "")
                + "\nSearch afresh for places or things that fit ALL of that. Check each one against every point and leave out any that "
                "fails, or that they turned down. Give up to three that fit, best first, each with the facts they asked about. If nothing "
                "fits it all, name the closest and say which point it misses. Keep names and personal details out of your searches.")

    def _same_thing(self, query: str) -> bool:
        return self.live() and bool(self.queries) and bool(_words(query) & _words(" ".join(self.queries)))

    def after(self, text: str, reply_text: str, searched: list, other_tools: bool = False) -> None:
        """A turn is over."""
        text = intents.strip_wake(text or "").strip()[:300]
        if searched:
            if not self._same_thing(" ".join(q for q, _ in searched)):
                self.clear()  # something new altogether
            self.queries = [*self.queries, *(q for q, _ in searched)][-6:]
            self.found = "\n".join(str(f) for _, f in searched)[:FOUND_CHARS]
        elif not self.live() or other_tools:
            return  # (a timer in the middle doesn't end it, or keep it going)
        if searched or self.changes(text):
            self.asked = [*self.asked, text][-MOST_LINES:]
            self.said = [*self.said, (reply_text or "")[:220]][-4:]
        self.t = time.time()

    def context(self, text: str) -> str:
        """What Claude is told, while it's what they're talking about."""
        if not self.live():
            return ""
        out = ("\nThe look-up you're both talking about. They asked: " + " / ".join(self.asked[-4:]) + f"\nWhat it found:\n{self.found}\n"
               "\"It\", \"that\" and \"the first one\" mean this, not anything older. A question about something above: answer from it. But if "
               "they change or add to what they want (another area, price, size, a better one), these results don't cover that: call "
               "web_search again at once, without offering to and without a word first.")
        if self.changes(text):
            out += " Their new line does exactly that, so search now, before you answer."
        return out


SHORT = ("\nAnything you looked up: at most two short sentences, about 30 words in all. The one best answer first, with just what they asked "
         "about. No runners-up, no sources, no \"check before you go\", unless they ask.")

NUDGE = ("[System note, not from the user: they changed what they're looking for and you answered from the old results (it was not said out "
         "loud). Call web_search now with all they've asked for, then give the answer in two short sentences. Don't apologise or mention "
         "this. Only if their line has nothing to do with that look-up, just answer it.]")
