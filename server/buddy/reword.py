"""Plan S 4d: the built-in replies, said a little differently each time, with the facts untouched.

The rules still decide and do the thing ("set the alarm for seven"); only the words of the confirmation are offered to the
free Groq model to vary, and only if it answers inside REWORD_BUDGET_S. Anything slow, missing, or changed in its facts
(a number, a time, a name, a day) is thrown away and the fixed reply is said. No Claude fallback here: this is for a
quick "done", never worth a paid call or a wait.
"""
from __future__ import annotations

import asyncio
import logging
import re

log = logging.getLogger("buddy.reword")

REWORD_BUDGET_S = 0.4  # past this the fixed reply goes out as it was (it was 0.8 and added most of that to every confirmation)
LIGHT = {"thanks", "alarm", "alarm_in", "timer", "reminder", "snooze", "quiet_mode",
         "quiet_end", "new_chat", "carry_on"}  # simple confirmations (answers to a question, like the time, are said at once). Never lists, errors, "say that again", or anything with an instruction

_NUMBER_WORDS = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
                 "eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred half quarter noon midnight "
                 "first second third").split()
_DAY_WORDS = ("monday tuesday wednesday thursday friday saturday sunday january february march april may june july august "
              "september october november december today tomorrow tonight yesterday morning afternoon evening am pm").split()
_FACT_WORDS = set(_NUMBER_WORDS) | set(_DAY_WORDS)
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’:.\-]*")


def facts(text: str) -> set[str]:
    """What a reworded line must keep, and must not add: numbers and times, number words, days and months, and names (a
    capital letter that isn't the start of a sentence)."""
    out: set[str] = set()
    for m in re.finditer(r"\d+(?:[:.]\d+)?", text):
        out.add(m.group().lstrip("0") or "0")
    start = True
    for m in _WORD.finditer(text):
        w = m.group().strip(".'’:-").lower()
        prev = text[:m.start()].rstrip()
        start = not prev or prev[-1] in ".!?"
        if w in _FACT_WORDS:
            out.add(w)
        elif m.group()[0].isupper() and not start and w not in ("i", "i'm", "i'll", "i've", "i'd"):
            out.add(w)
    return out


def keeps_the_facts(original: str, new: str) -> bool:
    a, b = facts(original), facts(new)
    return a == b  # nothing lost, nothing invented


def sound_enough(original: str, new: str) -> bool:
    n = len(new.split())
    return bool(new.strip()) and n <= max(8, 2 * len(original.split()) + 4) and "\n" not in new and not re.search(r"[*_#`<>]", new)


async def light(groq, settings, said: str, reply: str) -> str:
    """The reply in fresh words, or the reply itself."""
    if groq is None or not settings["reword_builtin"] or not groq.ready():
        return reply
    user = settings["user_name"] or "the user"
    system = (f"You are {settings['assistant_name']}, {user}'s voice assistant and friend. Say the reply below in slightly "
              "different words, as a mate would, in British English, spoken aloud (no lists, markdown or emojis). Keep every "
              "fact exactly the same: every number, time, name, day and date, and any instruction in it. Add nothing. "
              "No jokes. About the same length. Reply with only the words to say.")
    try:
        said_back = await asyncio.wait_for(
            groq.small(system, f'They said: "{said}"\nReply to reword: "{reply}"', max_tokens=80), timeout=REWORD_BUDGET_S)
    except Exception as e:  # noqa: BLE001 - never lose the reply
        log.info("built-in reply not reworded: %s", e)
        return reply
    out = (said_back or "").strip().strip('"').strip()
    if sound_enough(reply, out) and keeps_the_facts(reply, out):
        return out
    log.info("a reworded reply changed the facts or its shape: said as written")
    return reply
