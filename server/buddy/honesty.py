"""Buddy must not say it did something it didn't do.

Claude sometimes ends a turn with "Done, I've added that to the check-up" without having called the tool that
does it, so nothing was saved and the person is told it was. This looks at the finished reply and at which tools
really ran (and worked) during the turn. If the reply claims an action that no matching tool backed, the brain
asks Claude once to do it properly or admit it; if it still claims it, the reply is replaced by an honest one.

Only clear first-person claims count ("I've added", "done, saved", "alarm's set"), and only when no tool that could
have done it ran successfully in this turn. When in doubt it lets the reply through: a missed catch is better than
a wrong correction.
"""
from __future__ import annotations

import re

# (what the reply claims, the tools that could truly have done it). Sending, music and volume already have
# their own checks in brain.py.
_WRITE = {"remember", "update_memory", "notes", "checkup", "save_account", "change_setting", "progress"}
_TIMED = {"set_alarm", "set_timer", "set_reminder", "schedule_check"}
_REMOVE = {"cancel_alarm", "forget", "clear_memory"}

_FIRST = r"(?:i'?ve|i have|i just|i'?ve just|i went ahead and|just|all|that'?s|it'?s|they'?re|alarm'?s|timer'?s|reminder'?s)"
CLAIMS: list[tuple[re.Pattern, set[str], str]] = [
    (re.compile(rf"\b(?:{_FIRST}\s+)?(?:added|saved|noted|written|logged|jotted|stored|remembered|recorded)\b"
                rf"[^.?!]{{0,40}}\b(?:check-?up|list|memory|notes?|that|it|page|website|what'?s next|progress|"
                rf"plan|roadmap)\b|"
                rf"^\W*(?:added|saved)\b|"
                rf"\b{_FIRST}\s+(?:added|saved|noted|stored|remembered|recorded)\b|"
                rf"\b(?:{_FIRST}\s+)?(?:put|popped)\b[^.?!]{{0,25}}\b(?:check-?up|list|memory|notes?|page|website)\b|"
                rf"\b(?:it'?s|that'?s|they'?re|it is|that is)\s+(?:now\s+)?(?:on|in)\s+(?:the|your)\s+"
                rf"(?:page|list|website|check-?up)\b|"
                rf"\b(?:done|sorted|got it)\b[^.?!]{{0,20}}\b(?:added|saved|noted|remember(?:ed)?)\b", re.I),
     _WRITE, "saved that"),
    (re.compile(rf"\b(?:{_FIRST}\s+)?(?:set|scheduled|booked|created)\b[^.?!]{{0,30}}\b(?:alarm|timer|reminder|"
                rf"check)\b|\b(?:alarm|timer|reminder)(?:'s| is| has been)? (?:now )?set\b", re.I),
     _TIMED, "set that up"),
    (re.compile(rf"\b(?:{_FIRST}\s+)?(?:cancell?ed|deleted|removed|forgotten|wiped)\b[^.?!]{{0,30}}\b(?:alarm|"
                rf"timer|reminder|memory|memories|check|that|it|them)\b", re.I),
     _REMOVE, "removed that"),
]

# A reply about something done earlier, or an answer to a question about the past, is not a claim to check.
_PAST = re.compile(r"\b(earlier|before|already|yesterday|last (?:time|week|night)|ago)\b", re.I)
# Only a question about what already happened ("did you save it?") is left alone: "can you add X to the list?" is a
# request, and the answer to it is checked like any other (Dec 2026: every "can you add..." slipped through).
_ASKS = re.compile(r"^\W*(?:um+|uh+|so|and|hey buddy,?|buddy,?)?\s*(did|have|has|were|was|what did|when did|why did)\b", re.I)

NUDGE = ("[System note, not from the user: you just said you did something, but no tool ran to do it this turn, so "
         "it has not happened. Start with \"Sorry, I hadn't actually done that.\" then call the right tool now. If "
         "you can't, say plainly that it isn't done.]")

# When the false claim was held back (never said out loud), the second try needs no apology: just do it.
NUDGE_UNSAID = ("[System note, not from the user: your reply said you did something, but no tool ran to do it this "
                "turn, so it has not happened (and it was not said out loud). Call the right tool now, then confirm "
                "in a few words. Don't apologise. If you can't do it, say plainly that it isn't done.]")

FALLBACK = "Sorry, I haven't actually done that yet. Could you say it again?"


def claims(sentence: str) -> bool:
    """Does this sentence say something was saved, set or removed?"""
    return any(p.search(sentence or "") for p, _, _ in CLAIMS)


class ClaimGate:
    """Holds back a spoken sentence that claims something was done until a tool has really done it.

    Dec 2026: Buddy said "Added to what's next: ..." out loud, the check caught that nothing had run, and the next
    words were "Sorry, I hadn't actually done that". Now the claim isn't spoken until it's true: the speech stream
    asks `hold` about each whole sentence; a held one is said by `release` once the tool has run, or dropped (and
    the honest retry is said instead).
    """

    def __init__(self, tool_log, request: str = ""):
        self.tool_log = tool_log    # callable: the turn's tool log so far
        self.request = request
        self.held: list[str] = []
        self.say = None             # set by the speech stream: how a released sentence is spoken

    def hold(self, sentence: str) -> bool:
        if self.held or (claims(sentence) and unbacked_claim(sentence, self.tool_log(), self.request)):
            self.held.append(sentence)  # (everything after a held claim waits too, to keep the order)
            return True
        return False

    def release(self) -> None:
        """Tools have run: say what was held if it's true now (what still isn't stays held)."""
        held, self.held = self.held, []
        for i, sentence in enumerate(held):
            if claims(sentence) and unbacked_claim(sentence, self.tool_log(), self.request):
                self.held = held[i:]
                return
            if self.say is not None:
                self.say(sentence)

    def drop(self) -> None:
        self.held = []


def backed_tools(tool_log: list[str]) -> set[str]:
    """Names of tools that ran in this turn and did not come back with an error."""
    out: set[str] = set()
    for line in tool_log or []:
        name = line.split("(", 1)[0].strip()
        result = line.split("->", 1)[1].strip().lower() if "->" in line else ""
        if name and not result.startswith(("error", "not cleared", "what should i")):
            out.add(name)
    return out


def unbacked_claim(reply: str, tool_log: list[str], request: str = "") -> str | None:
    """What the reply claims to have done if no matching tool really did it, else None."""
    text = reply or ""
    if _PAST.search(text) or _ASKS.match(request or ""):
        return None
    ran = backed_tools(tool_log)
    for pattern, tools, label in CLAIMS:
        if pattern.search(text) and not (tools & ran):
            return label
    return None
