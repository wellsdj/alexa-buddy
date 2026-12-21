"""What the skills and the brain both use."""
from __future__ import annotations

import random
import re
from dataclasses import dataclass, field


YES = re.compile(r"^\W*(yes|yeah|yep|yup|sure|please|go on|go for it|do it|ok(ay)?|alright|why not|"
                 r"go ahead|definitely|of course|think (about it|hard)|yes please)\b", re.I)

NO = re.compile(r"^\W*(no|nah|nope|don'?t|quick(ly)?|just (tell|give|answer)|short (answer|version)|"
                r"not now|no thanks?)\b", re.I)

# Said out loud while Buddy goes off to do something slow, so it never just goes quiet.
WHILE_I = {
    # Dec 2026: no "couldn't find that straight off, let me have a dig": they don't need the searching story.
    "retry": ["One sec.", "Hmm, one sec.", "Two secs."],
    "search": ["One sec, I'll look that up.", "Give me a sec, I'll check.", "Hang on, let me have a look.",
               "Two secs, I'll find out.", "Let me check that for you."],
    "think": ["One sec.", "Hmm, one sec.", "One sec, let me think.", "Good question. One sec."],
}

# A quick try that came back empty-handed: worth a proper go (other wordings, the web, thinking).
QUICK_FAIL = re.compile(r"\b(couldn'?t|can'?t|didn'?t|could not|cannot) (find|see|work out|get)\b|"
                        r"hasn'?t started|not sure how|no results|nothing (came up|found)", re.I)

# ...but not setup problems, which another try won't fix.
SETUP_PROBLEM = re.compile(r"isn'?t (set up|connected)|premium|my speaker|update buddy|settings|api key|"
                           r"music folder'?s empty|switched off", re.I)

_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine"}

_PICKS = {"one": 1, "won": 1, "first": 1, "1": 1, "two": 2, "to": 2, "too": 2, "second": 2, "2": 2, "three": 3,
          "third": 3, "3": 3, "four": 4, "for": 4, "fourth": 4, "4": 4, "five": 5, "fifth": 5, "5": 5, "six": 6,
          "sixth": 6, "6": 6, "seven": 7, "7": 7, "eight": 8, "8": 8, "nine": 9, "9": 9}

def _number_pick(text: str) -> int | None:
    """ "two", "the second one", "number 2", "sound three please" -> 2, 2, 2, 3."""
    for w in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if w in _PICKS and not (w in ("to", "too", "for") and len(text.split()) > 2):
            return _PICKS[w]
    return None

def quick_failed(text: str) -> bool:
    return bool(text and QUICK_FAIL.search(text) and not SETUP_PROBLEM.search(text))

async def say_while(ctx: dict, kind: str) -> None:
    """Speak a short "one sec" line once per turn, if the caller can (ctx["say"])."""
    say = ctx.get("say")
    if say and not ctx.get("said_while"):
        ctx["said_while"] = True
        await say(random.choice(WHILE_I[kind]))

@dataclass
class Reply:
    text: str
    actions: list[dict] = field(default_factory=list)
    follow_up: bool = False
    model: str = ""
    intent: str = ""
    ms: int = 0
    streamed: bool = False  # this text was already spoken as Claude wrote it
    slower: bool = False  # say it at a slower speed this one time ("say that slower")
    keep: bool = False  # said again and again: record it once and replay that (no voice credits)
    soft: bool = False  # no question asked: listen quietly for a moment (no light), only to the same voice
