"""Holding on to what he's after when a chat goes back and forth (23 Dec 2026: "it gets exactly what I want, with that goal in mind").

The night before, planning a day out took fourteen goes. He said "no stadium tours", "you said those already", "stick to the ideas I
gave you", and each new answer kept to the newest line and forgot the rest. All his lines were there to read; nothing said that they
all still counted, and the quickest model was answering.

So once he pushes back: Claude is shown everything he has asked for in this chat as one list that all still stands, and the better
model answers. Worked out afresh from the conversation each time: nothing is stored, no extra call is made, nothing waits."""
from __future__ import annotations

import re
import time

from . import intents

SAME_CHAT_S = 5 * 60   # a longer silence than this starts something new
LASTS = 6              # of his lines: how long after he pushed back it still counts
MOST_LINES = 12

_LEAD = r"^\W*(?:(?:um+|uh+|er+m?|okay|ok|so|well|but|and|right|yeah|buddy|hey buddy)\b\W*)*"
_PUSH = re.compile(
    r"\byou(?:'ve| have)? (?:already|just) (?:said|told|gave|suggested|mentioned)\b|\byou(?:'ve| have)? (?:said|suggested|mentioned) (?:that|those|these|them|it) (?:already|before)\b|"
    r"\bi(?:'ve)? (?:already |just )?told you\b|\bi already (?:said|gave|asked)\b|"
    r"\b(?:that'?s |it'?s |this is )?not (?:quite |really |exactly )?what i(?:'m| am| was)? (?:want\w*|ask\w*|mean\w*|meant|said|after|looking)\b|"
    r"\bi (?:meant|was trying to say|didn'?t (?:say|mean|ask))\b|\bwhat i (?:meant|was trying to say|said was)\b|"
    r"\bi (?:want(?:ed)?|asked|told) you to (?:just )?(?:stick|keep|find|give|only)\b|\b(?:just )?(?:stick|keep) (?:it )?to (?:the |what |more |my |things|ideas|london)|"
    r"\byou (?:haven'?t|have not) (?:said|suggested|mentioned|told me)\b|\b(?:nothing|not anything) like (?:that|those|related)\b|"
    r"\bdon'?t (?:do|give me|say|suggest) (?:anything like|any more|those|that one)\b|\bi (?:don'?t|do not) want\b.{3,}|"
    r"\bwhat (?:the hell )?are you (?:on about|talking about)\b|\byou(?:'re| are) not (?:listening|getting it)\b", re.I)
_NO_BUT = re.compile(_LEAD + r"(?:no|nope|nah)\b[,.]?\s+(?!thanks?\b|thank you|problem|worries|need\b|it'?s (?:fine|okay|ok)\b|never ?mind)(?:\w+\W+){3,}", re.I)


def pushes_back(text: str, plainly: bool = False) -> bool:
    """Is he saying the last answer wasn't what he wanted? plainly: "no, ..." on its own isn't enough."""
    t = intents.strip_wake(text or "").strip()
    return bool(_PUSH.search(t) or (not plainly and _NO_BUT.match(t)))


_NOTE = re.compile(r"^\W*(?:already (?:named|suggested|said|offered|mentioned|used)\b.*:|(?:used up|ruled out|turned down|not allowed)\b.*:|"
                   r"(?:they|the user|he|she) (?:wants?|likes?|asked|said|told|needs?|(?:has|have|'ve) (?:asked|said))\b|"
                   r"(?:so )?(?:a |i )?(?:fresh|new|need a|need to|should) (?:\w+ )?search\b)", re.I)


def is_note(sentence: str) -> bool:
    """A note to itself, not something to say to him."""
    return bool(_NOTE.match(sentence or ""))


def _his_lines(conv, text: str) -> list[str]:
    """What he has said in this chat, oldest first, ending with the new line."""
    lines, later = [], time.time()
    for m in reversed(getattr(conv, "history", None) or []):
        t = m.get("t") or later
        if later - t > SAME_CHAT_S:
            break
        later = t
        if m.get("role") == "user":
            lines.append(str(m.get("content", "")))
    lines.reverse()
    if not lines or lines[-1] != text:
        lines.append(text)
    return lines


def live(conv, text: str) -> bool:
    """Has he pushed back, now or in his last few lines? (There has to be something of Buddy's to push back on.)"""
    lines = _his_lines(conv, text)
    # "What's sixty dollars in pounds?" "No, just give me the number." is one small fix, not a goal being lost.
    return len(lines) > 1 and any(pushes_back(x, plainly=len(lines) < 3) for x in lines[-LASTS:])


def context(conv, text: str) -> str:
    """What Claude is told then. No times in it: the head start must ask the very same thing."""
    if not live(conv, text):
        return ""
    lines = [x.strip()[:260] for x in _his_lines(conv, text) if len(x.split()) >= 4][-MOST_LINES:]
    return ("\nThey've had to correct you, so slow down and get this one exactly right. Everything they've said in this chat, oldest first:\n"
            + "\n".join(f"- {x}" for x in lines)
            + "\nWork out the one thing they're really after. Every line about it still counts, unless a later one changes it. What they said they like "
            "is the pattern to match: give more of that kind, not the same places again, and not something merely nearby. Anything you've already "
            "named, or they've turned down, is used up: never offer it or a close copy again. Check each thing you're about to say against every "
            "line and drop any that fails. If two lines really clash, ask one short question instead of guessing. Do all of that "
            "silently: every word you write is said out loud, so no lists of what's been named, no plan, no repeating their rules, no apology, just the better answer. If the new line is about something else, just answer it.")
