"""Saying things again: "say that again", "the last bit", "slower", "just the number" (Plan S, 1c, Dec 2026).

Before, every one of these repeated the whole last message, so Wells heard a long answer four times in a row, and an
error message was read out again each time. Now each means what it says:
  again / say that again  -> the last answer, as it was said (always the whole answer, even after "the last bit")
  the last bit            -> just its last sentence
  slower                  -> the same words, said at a slower speed (the reply's `slower` flag; tts.py does it)
  just the number         -> only the number, with its unit
  an error                -> said again once as it was; after that, one short line
"""
from __future__ import annotations

import re

from .. import intents
from .base import QUICK_FAIL, SETUP_PROBLEM, Reply

ERROR_INTENTS = ("error", "llm_error")
NOTHING_YET = "I haven't said anything yet."
NO_NUMBER = "There wasn't a number in that."
SHORT_ERROR_WORDS = 12  # an error said a second time: this long at most

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_NUMBER = re.compile(r"\d+(?::\d{2})?(?:\.\d+)?(?:\s?(?:°\s?[CF]|%|percent\b|degrees\b|minutes?\b|hours?\b|seconds?\b|"
                     r"[ap]\.?m\.?\b|pounds?\b|pence\b|miles?\b|km\b))?", re.I)


def last_bit(text: str) -> str:
    """The last sentence of what was said."""
    sentences = [s.strip() for s in _SENTENCE_END.split((text or "").strip()) if s.strip()]
    return sentences[-1] if sentences else (text or "").strip()


def only_the_number(text: str) -> str:
    """The first number in what was said, with its unit ("8 °C", "10:26 AM", "40 percent"); "" if there isn't one."""
    m = _NUMBER.search(text or "")
    return m.group(0).strip() if m else ""


def summarise_error(text: str) -> str:
    """An error message in one short line: its first sentence, cut to a dozen words."""
    first = _SENTENCE_END.split((text or "").strip())[0].rstrip(".!? ,")
    words = first.split()
    if len(words) > SHORT_ERROR_WORDS:
        first = " ".join(words[:SHORT_ERROR_WORDS]).rstrip(",;: ")
    return first + "."


def is_error(text: str, intent: str) -> bool:
    return intent in ERROR_INTENTS or bool(QUICK_FAIL.search(text or "") or SETUP_PROBLEM.search(text or ""))


class RepeatSkill:
    TOOLS: list = []

    async def intent_repeat(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        said = conv.last_reply
        if not said:
            return Reply(NOTHING_YET, intent=it.name)
        what = (it.args or {}).get("what", "all")
        if conv.repeat_of != said:  # a new answer: count from the start
            conv.repeat_of, conv.repeats = said, 0
            conv.repeat_error = is_error(said, conv.last_intent)
        if what == "last_bit":
            return Reply(last_bit(said), intent=it.name)
        if what == "number":
            return Reply(only_the_number(said) or NO_NUMBER, intent=it.name)
        conv.repeats += 1
        if conv.repeat_error and conv.repeats > 1:
            return Reply(summarise_error(said), intent=it.name)  # an error is never read out in full more than twice
        return Reply(said, intent=it.name, slower=what == "slower")
