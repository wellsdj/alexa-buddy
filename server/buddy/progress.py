"""The progress website (/progress): what's shipped, what's next, and what's waiting on you.

The page holds no content of its own. It reads data/progress.json through /api/progress, so adding a "next" is just
text: say "add a dishwasher timer to what's next" and it's on the page, in the same design, a moment later.
data/progress.json is private (never committed); the first time it's needed it starts from the SEED below.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import version

MAX_ITEMS = 40
SEED = {
    "headline": "What Buddy can do now, and what's coming.",
    "stats": [],
    "shipped": [
        {"no": "0.6", "tag": "Looser commands", "title": "Casual wording works without Claude.",
         "text": "\"Uh, can you say that again?\" and \"now go to volume 2\" are understood by the quick rules, so they're instant and free."},
        {"no": "0.7", "tag": "Groq, AI news, fixes", "title": "Small jobs get a free helper.",
         "text": "A daily \"anything new in AI?\" line from free sources. \"Off\" stops the music, goodbyes end the chat quietly, and Buddy never says an alarm \"was never set\"."},
        {"no": "0.8", "tag": "Less Claude", "title": "Time and date answers cost nothing.",
         "text": "Hand-written variants, never the same one twice in a row, and long chats fold up by size."},
        {"no": "1.0", "tag": "Jobs", "title": "Jobs with a watcher, and Buddy knows what they're doing.",
         "text": "Look-only commands run by a small program, with a record Buddy answers from: \"what are you doing?\", \"what's the plan?\", pause, stop."},
        {"no": "1.1", "tag": "Skills", "title": "Saved know-how, taught by voice.",
         "text": "Ten starter skills as plain files. Unknown skill? It asks to be taught. Every change keeps a backup."},
    ],
    "next": [],
    "todo": [],
    "footnote": "",
}


# What Buddy can do right now. It lives in the code (it changes with each version) and shows on the page.
CAN = [
    {"title": "Talk, set alarms and timers", "text": "Voice in and out, alarms, timers, reminders, weather, music, and a good memory."},
    {"title": "Small talk for free", "text": "Chit-chat and weather wording go to Groq, in Buddy's voice. Real questions go to Claude."},
    {"title": "Run jobs for you", "text": "Plan, say yes, then watch it work: files, folders, git and tests. One board for every kind of job."},
    {"title": "Code like Claude Code", "text": "Says the price first and waits for your yes. Then it plans, edits, runs the tests and fixes, on its own branch. Keep it, undo it, or put it live."},
    {"title": "Work on your projects and GitHub", "text": "Your folders and your GitHub repos (it can download one, or open a pull request after a yes). It reads BUDDY.MD for your rules."},
    {"title": "Find and read your files", "text": "Documents, Desktop and Downloads, read-only. Never passwords, bank or other private things."},
    {"title": "Keep out of other people's chats", "text": "Stricter when people are talking or a video is on. \"Not you\" and quiet mode work, and /wakes shows why it woke."},
    {"title": "Review your code", "text": "Says how big it is first. Haiku for most, and asks if you want Sonnet 5.5 or the bigger Groq model for a big one."},
    {"title": "Learn skills, and spot habits", "text": "Teach it by voice. Ask the same thing three times and it offers to save it."},
    {"title": "Watch your inbox, read only", "text": "Tells you about Vinted, Claude and Matthew de Tere. Never opens, sends or deletes anything."},
    {"title": "Check itself", "text": "\"Check yourself\" gives one line on keys, voice credits, internet, disk and the desk unit."},
    {"title": "Morning and evening rundowns", "text": "Weather, alarms, homework, AI news and what changed, for no tokens."},
]


def _clip(text: str, n: int) -> str:
    return " ".join(str(text or "").split())[:n]


def split_title(phrase: str) -> tuple[str, str]:
    """A spoken idea becomes a short title and the rest as the text: split at the first full stop, colon or dash."""
    phrase = " ".join(str(phrase or "").split()).strip(" .,;")
    m = re.search(r"[:.;]\s+|\s[-–—]\s|,\s(?:so|because|which|then)\s", phrase)
    if m and 8 <= m.start() <= 90:
        return _clip(phrase[:m.start()], 90).capitalize(), _clip(phrase[m.end():], 400)
    if len(phrase) > 90:
        cut = phrase.rfind(" ", 0, 80)
        return _clip(phrase[:cut if cut > 20 else 80], 90).capitalize(), _clip(phrase, 400)
    return phrase[:1].upper() + phrase[1:], ""


class ProgressBoard:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / "progress.json"

    def load(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
            if isinstance(d, dict):
                return d
        except (OSError, ValueError):
            pass
        d = json.loads(json.dumps(SEED))
        self.save(d)
        return d

    def save(self, d: dict) -> None:
        d["updated"] = time.strftime("%-d %B")
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1))
        tmp.replace(self.path)

    def public(self) -> dict:
        d = self.load()
        d["version"] = version.UPDATE_NUMBER
        d.setdefault("can", CAN)
        d.setdefault("updated", time.strftime("%-d %B"))
        return d

    # ---- changing it ----
    def add(self, which: str, title: str, text: str = "", **extra) -> dict:
        if which not in ("next", "todo", "shipped"):
            raise ValueError("that isn't a list on the page")
        title = _clip(title, 90)
        if not title:
            raise ValueError("say what to add")
        d = self.load()
        if len(d[which]) >= MAX_ITEMS:
            raise ValueError("that list is full")
        item = {"title": title, "text": _clip(text, 400)}
        item.update({k: _clip(v, 80) for k, v in extra.items() if v})
        if which == "next":
            item.setdefault("no", "+")
        d[which].append(item)
        self.save(d)
        return item

    def remove(self, which: str, n: int) -> dict:
        d = self.load()
        if which not in ("next", "todo", "shipped") or not 1 <= n <= len(d[which]):
            raise ValueError("there's nothing at that number")
        item = d[which].pop(n - 1)
        self.save(d)
        return item

    def ship(self, n: int, no: str = "", tag: str = "") -> dict:
        """A next item is done: it moves to shipped, with its text."""
        d = self.load()
        if not 1 <= n <= len(d["next"]):
            raise ValueError("there's no next item with that number")
        item = d["next"].pop(n - 1)
        d["shipped"].append({"no": no or version.UPDATE_NUMBER, "tag": tag or "Done", "title": item["title"],
                             "text": item.get("text", "")})
        self.save(d)
        return d["shipped"][-1]

    def set_stats(self, stats: list[dict], headline: str = "") -> None:
        d = self.load()
        d["stats"] = stats
        if headline:
            d["headline"] = headline
        self.save(d)

    def read_next(self, limit: int = 3) -> str:
        nxt = self.load()["next"]
        if not nxt:
            return "There's nothing on the next list."
        names = [i["title"] for i in nxt[:limit]]
        more = f", and {len(nxt) - limit} more" if len(nxt) > limit else ""
        return "Next up: " + "; ".join(names) + more + "."
