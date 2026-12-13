"""Homework that's due next school day: Buddy mentions it has something to tell you, once, when there's a lull."""
from __future__ import annotations

import json
import random
import re
import time
from datetime import date, timedelta
from pathlib import Path

FROM_MEMORY = re.compile(r"^Homework from Bromcom, checked [^:]*(?::\d\d)?: ", re.I)
ASKING = re.compile(r"\bwhat (?:did|do|were|was it) you (?:want(?:ed|ing)?(?: to)?|going to|gonna|wanna) (?:tell|say)\b|"
                    r"\bwhat (?:was it )?you wanted to (?:tell|say)\b|\bwhat(?:'s| is) (?:the )?(?:thing|it) you wanted\b", re.I)
YES = re.compile(r"^\W*(?:(?:yeah|yes|yep|um+|uh+|oh|ok(?:ay)?|so|go on|go ahead|sure|hey buddy|buddy)\W*)*"
                 r"(?:what(?:'s| is it| then| was it)?|tell me(?: then)?|go on|go ahead|yes|yeah|yep|sure|ok(?:ay)?)?\W*$", re.I)
NO = re.compile(r"^\W*(?:no\b|nope|nah|not now|later|not yet|leave it)", re.I)
NUDGES = ["Oh, and I want to tell you something, when you've got a sec.",
          "By the way, I've got something to tell you. Whenever you're ready.",
          "Also, not to be dramatic, but I've got something to tell you."]
LATER = "Righto, it can wait. Not forever, sadly."


def save(data_dir: Path, text: str) -> None:
    old = load(data_dir)
    (data_dir / "homework.json").write_text(json.dumps({"at": time.time(), "text": text, "nudged": old.get("nudged", "")}))


def load(data_dir: Path) -> dict:
    try:
        return dict(json.loads((data_dir / "homework.json").read_text()))
    except (OSError, ValueError):
        return {}


def mentioned(data_dir: Path, today: date) -> None:
    """They've heard about it today (or been told there's news): don't bring it up again."""
    d = load(data_dir)
    if d:
        d["nudged"] = today.isoformat()
        (data_dir / "homework.json").write_text(json.dumps(d))


def latest(data_dir: Path, memories: list) -> tuple[float, str]:
    """The last reading of the homework page, even after a restart."""
    d = load(data_dir)
    if d.get("text"):
        return float(d.get("at") or 0), d["text"]
    found = [m for m in memories if FROM_MEMORY.match(m.text)]
    if not found:
        return 0.0, ""
    m = max(found, key=lambda m: m.created)
    text = FROM_MEMORY.sub("", m.text)
    save(data_dir, text)
    return m.created, text


def due(text: str, day: date) -> list[str]:
    """The sentences about work due on that day."""
    name, mon = f"{day:%A}", f"{day:%b}"
    number = rf"(?:the )?0?{day.day}(?:st|nd|rd|th)?"
    when = re.compile(rf"\b{number}(?: of)? {mon}|\b{mon}[a-z]* {number}\b|"
                      rf"\bdue (?:on |by |this |next )?{name}\b(?!,? (?:the )?\d)", re.I)
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text or "") if when.search(s)]


def day_word(day: date, today: date) -> str:
    return "tomorrow" if day == today + timedelta(days=1) else f"on {day:%A}"


def spoken(items: list[str], day: date, today: date) -> str:
    opener = random.choice(["Right, brace yourself.", "Bad news, delivered kindly.", "It's the H word, I'm afraid."])
    return f"{opener} You've got homework due {day_word(day, today)}. " + " ".join(items)
