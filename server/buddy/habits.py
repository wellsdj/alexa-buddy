"""Habit suggestions (1.5): ask Buddy the same thing three times and it offers to save it as a skill.

Only requests that went to Claude are counted (the quick rules already answer the others for free), and only
the words that matter, so "what's a good bedtime story" and "tell me a good bedtime story" count as one habit.
It asks once per habit: a "no" is remembered. data/habits.json is private.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

THRESHOLD = 3
KEEP = 200
STOP = set("""a an the and or but so to of for in on at by with about please can could would you i me my we us it its is are
was were be do does did tell give show let get make just now then also again some any this that these those what whats
how hows who when where why which there here up out if as from not no yes hey buddy okay ok""".split())


def key(text: str) -> str:
    words = [w for w in re.findall(r"[a-z]+", (text or "").lower().replace("'", "")) if w not in STOP and len(w) > 1]
    return " ".join(sorted(set(words)))


class Habits:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / "habits.json"
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def _save(self) -> None:
        if len(self.data) > KEEP:      # forget the oldest one-offs
            old = sorted(self.data, key=lambda k: self.data[k]["last"])[: len(self.data) - KEEP]
            for k in old:
                del self.data[k]
        try:
            self.path.write_text(json.dumps(self.data))
        except OSError:
            pass

    def see(self, text: str) -> dict | None:
        """Count this request. Returns the habit (key, example, count) the moment it should be offered, once."""
        k = key(text)
        if len(k.split()) < 2:
            return None
        h = self.data.setdefault(k, {"count": 0, "example": text.strip()[:140], "last": 0, "state": "new"})
        h["count"] += 1
        h["last"] = time.time()
        offer = h["count"] >= THRESHOLD and h["state"] == "new"
        if offer:
            h["state"] = "asked"
        self._save()
        return {"key": k, "example": h["example"], "count": h["count"]} if offer else None

    def declined(self, k: str) -> None:
        if k in self.data:
            self.data[k]["state"] = "declined"
            self._save()

    def saved(self, k: str) -> None:
        if k in self.data:
            self.data[k]["state"] = "saved"
            self._save()


def skill_name(example: str) -> str:
    words = [w for w in re.findall(r"[a-z]+", example.lower().replace("'", "")) if w not in STOP][:3]
    return " ".join(words) or "my habit"
