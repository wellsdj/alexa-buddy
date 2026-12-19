"""Ready-made wordings: a program fills in the live facts, so quick answers need no Claude call at all.

Each kind has several hand-written variants, picked at random but never the same one twice in a row.
A fact (a time, a date) is always put in exactly as given."""
from __future__ import annotations

import random

VARIANTS: dict[str, list[str]] = {
    "time": ["It's {time}.", "It's {time} now.", "Right now it's {time}.", "The time is {time}."],
    "date": ["It's {date}.", "Today is {date}.", "Today's {date}.", "It's {date} today."],
}
_last: dict[str, int] = {}


def say(kind: str, **facts: str) -> str:
    """One variant of `kind` with the facts in. Never the same variant twice running (when there's a choice)."""
    options = VARIANTS[kind]
    i = random.randrange(len(options))
    if len(options) > 1 and i == _last.get(kind):
        i = (i + 1 + random.randrange(len(options) - 1)) % len(options)
    _last[kind] = i
    return options[i].format(**facts)
