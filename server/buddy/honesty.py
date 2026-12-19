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
_WRITE = {"remember", "update_memory", "notes", "checkup", "save_account", "change_setting"}
_TIMED = {"set_alarm", "set_timer", "set_reminder", "schedule_check"}
_REMOVE = {"cancel_alarm", "forget", "clear_memory"}

_FIRST = r"(?:i'?ve|i have|i just|i'?ve just|i went ahead and|just|all|that'?s|it'?s|they'?re|alarm'?s|timer'?s|reminder'?s)"
CLAIMS: list[tuple[re.Pattern, set[str], str]] = [
    (re.compile(rf"\b(?:{_FIRST}\s+)?(?:added|saved|noted|written|logged|jotted|stored|remembered|recorded)\b"
                rf"[^.?!]{{0,40}}\b(?:check-?up|list|memory|notes?|that|it)\b|"
                rf"\b{_FIRST}\s+(?:added|saved|noted|stored|remembered|recorded)\b|"
                rf"\b(?:{_FIRST}\s+)?(?:put|popped)\b[^.?!]{{0,25}}\b(?:check-?up|list|memory|notes?)\b|"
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
_ASKS = re.compile(r"^\W*(did|have|has|were|was|do|does|is|are|can|could|will|would|what|when|why|how)\b", re.I)

NUDGE = ("[System note, not from the user: you just said you did something, but no tool ran to do it this turn, so "
         "it has not happened. Start with \"Sorry, I hadn't actually done that.\" then call the right tool now. If "
         "you can't, say plainly that it isn't done.]")

FALLBACK = "Sorry, I haven't actually done that yet. Could you say it again?"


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
    if _PAST.search(text) or "?" in (request or "") or _ASKS.match(request or ""):
        return None
    ran = backed_tools(tool_log)
    for pattern, tools, label in CLAIMS:
        if pattern.search(text) and not (tools & ran):
            return label
    return None
