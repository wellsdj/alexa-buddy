"""The progress website: add to "what's next" (or what's waiting on them) by voice, and it's on the page.

Dec 2026, from a chat where five things were added by voice: Buddy said "added" when nothing had been saved (twice the item
never reached the page at all), put one on twice, cut a line off mid-word, and read back only the first two items.
So adding is done by this code, not by Claude's say-so: "add something to the list" asks what, the next thing said
is saved, and the answer is read back from what was really written ("Added, number 9: ...").
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from .. import intents
from ..progress import AlreadyThere, ProgressBoard, split_title
from .base import Reply

log = logging.getLogger("buddy.progress")

RECENT_S = 20 * 60  # "the list" means the website's list for this long after it was last talked about

_NEVER_MIND = re.compile(r"^\W*(?:never ?mind|forget it|nothing|cancel(?: that)?|no(?:pe)?|leave it|don'?t worry)"
                         r"(?: about it)?\W*$", re.I)
# "I can't remember, one sec", "Oh yeah, I remember now", "go on": no item in that, so keep waiting for it.
_NOT_YET = re.compile(r"\b(?:can'?t remember|one sec(?:ond)?|give me (?:a|one) (?:sec(?:ond)?|minute|moment)|hang on|"
                      r"hold on|wait|let me think|i remember now|i'?ve got it|i know|got it|okay|ok|right|yeah|go on)\b",
                      re.I)
_LEAD_IN = re.compile(r"^\W*(?:(?:hey )?buddy[\s,.]*)?(?:(?:um+|uh+|er+|so|okay|ok|right|and|oh|yeah)[\s,.]+)*"
                      r"(?:(?:the )?(?:new |last |first |next |other )?(?:item|thing|one)(?: (?:i (?:want|would like|'d "
                      r"like) to add|is))?(?: is)?(?: that)?[\s,:]+|(?:is )?that[\s,]+|it'?s that[\s,]+|"
                      r"(?:i'?d like|i want) (?:you )?to add(?: that)?[\s,]+|add(?: that)?[\s,]+)?", re.I)
_BIG_PLAN = re.compile(r"\b(?:big|proper|detailed|whole) plan\b|\bplan (?:for|over) (?:that|it|this)\b", re.I)

TITLE_SYSTEM = ("Turn what someone said out loud (speech-to-text, rambling) into one item for a to-build list about "
                "their voice assistant, Buddy. Reply with JSON only: {\"title\": \"...\", \"text\": \"...\"}. title: "
                "at most 8 words, plain, like \"The kitchen timer is too quiet\". text: one or two clear "
                "sentences with everything they asked for, in their meaning (no ums, no new ideas). If they asked for "
                "a plan to be made first, end the text with \"Needs a big plan first.\"")


class ProgressSkill:
    TOOLS = [{"type": "function", "function": {
        "name": "progress", "description": (
            "The progress website (the page showing what's shipped, what's next and what's waiting on them). Add a "
            "new 'next' item (title, and any detail as text), add something for them to do (todo), move a next item "
            "to shipped (ship n), remove an item (remove, list + n), or read what's next. It shows on the page at once. "
            "Only say something was added after this tool says so, and say it the way the tool does."),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["add_next", "add_todo", "ship", "remove", "read"]},
            "title": {"type": "string", "description": "a short title"},
            "text": {"type": "string", "description": "the detail, in full"},
            "effect": {"type": "string", "description": "add_next: what it changes, a few words"},
            "list": {"type": "string", "enum": ["next", "todo", "shipped"]},
            "n": {"type": "integer", "description": "the item's number on the page, from 1"}},
            "required": ["action"]}}}]

    @property
    def progress(self) -> ProgressBoard:
        if self._progress is None:
            self._progress = ProgressBoard(self.settings.data_dir)
        return self._progress

    def _progress_touched(self) -> None:
        self._progress_at = time.time()

    def _progress_recent(self) -> bool:
        return time.time() - getattr(self, "_progress_at", 0.0) < RECENT_S

    @staticmethod
    def _added_words(i: dict, which: str = "next") -> str:
        where = "what's next" if which == "next" else "your list on the page"
        return f"Added, number {i.get('n', '?')} on {where}: {i['title']}."

    async def tool_progress(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        p = self.progress
        self._progress_touched()
        try:
            act = a.get("action")
            if act in ("add_next", "add_todo"):
                which = "next" if act == "add_next" else "todo"
                try:
                    i = p.add(which, str(a.get("title") or ""), str(a.get("text") or ""),
                              **({"effect": str(a.get("effect") or "")} if which == "next" else {}))
                except AlreadyThere as e:
                    said = f"That's already on the page, number {e.n}: {e.item.get('title', '')}. I haven't added it twice."
                    return said, said, []
                said = self._added_words(i, which) + " It's on the page."
            elif act == "ship":
                i = p.ship(int(a.get("n") or 0))
                said = f"Moved to shipped: {i['title']}."
            elif act == "remove":
                i = p.remove(str(a.get("list") or "next"), int(a.get("n") or 0))
                said = f"Removed {i['title']} from the page."
            else:
                said = p.read_next()
            return said, said, []
        except ValueError as e:
            return f"error: {e}", f"I can't do that: {e}.", []

    async def _tidy_item(self, spoken: str) -> tuple[str, str]:
        """A short title and a clear line from a rambling spoken idea (one quick Haiku call; plain splitting if
        that isn't possible). The words are only reworded, never added to."""
        from ..brain import parse_json_loose
        title, text = split_title(spoken)
        if len(spoken.split()) <= 8 and not text:
            return title, ""  # already a title ("a dishwasher timer"): nothing to tidy, no call
        llm = getattr(self, "llm", None)
        if llm is None or not getattr(llm, "ready", lambda: True)():
            return title, text or spoken
        try:
            res = await asyncio.wait_for(llm.chat(
                [{"role": "system", "content": TITLE_SYSTEM}, {"role": "user", "content": spoken[:1500]}],
                tier="fast", json_mode=True, max_tokens=200), timeout=6.0)
            d = parse_json_loose(res.content or "")
            if isinstance(d, dict) and str(d.get("title") or "").strip():
                return str(d["title"]).strip().rstrip("."), str(d.get("text") or text or spoken).strip()
        except Exception as e:  # noqa: BLE001 - the plain split is fine
            log.info("progress title helper skipped: %s", e)
        return title, text or spoken

    async def _add_spoken(self, spoken: str, which: str = "next") -> Reply:
        spoken = _LEAD_IN.sub("", spoken or "", count=1).strip(" .,")
        if len(spoken.split()) < 2:
            return Reply("Sorry, I didn't catch what to add. Say it again?", intent="progress", follow_up=True)
        title, text = await self._tidy_item(spoken)
        extra = {}
        if which == "next" and _BIG_PLAN.search(spoken):
            extra["needs"] = "A big plan from Claude first"
            if "plan" not in text.lower():
                text = (text + " Needs a big plan first.").strip()
        try:
            i = self.progress.add(which, title, text, **extra)
        except AlreadyThere as e:
            return Reply(f"That one's already on the page, number {e.n}: {e.item.get('title', '')}. I haven't "
                         f"added it twice.", intent="progress")
        except ValueError as e:
            return Reply(f"I couldn't add that: {e}.", intent="progress")
        self._progress_touched()
        said = self._added_words(i, which)
        if extra.get("needs"):
            said += " I've marked it as needing a big plan first."
        return Reply(said, intent="progress")

    async def progress_add_pending(self, text: str, conv, p: dict) -> Reply | None:
        """The answer to "What should it say?"."""
        rest = intents.strip_wake(text).strip() if intents.has_wake(text) else text.strip()
        if _NEVER_MIND.match(rest):
            return Reply("Okay, nothing added.", intent="progress")
        # Only "hang on", "I remember now"...: wait. "Yeah, I know, the lights flicker" has the item in it: add it.
        leftover = _NOT_YET.sub(" ", rest)
        leftover = re.sub(r"\b(?:um+|uh+|er+|oh|so|and|then|well|i|it|it'?s|the|a|now|that|this|me|you)\b|[^\w\s']", " ",
                          leftover, flags=re.I)
        if len(leftover.split()) < 2:
            tries = int(p.get("waits", 0)) + 1
            if tries <= 3:
                conv.pending = dict(p, waits=tries)  # still waiting for the item itself
                said = random_wait(rest)
                # "Go on then": they're about to say it, so listen. "No rush": they'll call when it comes back.
                return Reply(said, intent="progress", follow_up=said == "Go on then.")
            return Reply("No worries, nothing added. Say \"add something to what's next\" when it comes back to you.",
                         intent="progress")
        return await self._add_spoken(rest, p.get("list", "next"))

    async def intent_progress(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        p = self.progress
        generic = bool(it.args.get("generic"))
        if generic and not self._progress_recent():
            return None  # "the list" with no website talk lately: probably another list (notes, shopping)
        what = it.args.get("what")
        if what == "read":
            self._progress_touched()
            return Reply(p.read_next(), intent="progress")
        if what == "ask":
            self._progress_touched()
            conv.pending = {"intent": "progress_add", "list": "next"}
            return Reply(random_ask(), intent="progress", follow_up=True)
        return await self._add_spoken(it.args.get("idea", ""))


def random_ask() -> str:
    import random
    return random.choice(["Go on, what should it say?", "Sure, what's the new item?", "Righto, what should I add?"])


def random_wait(heard: str) -> str:
    import random
    if re.search(r"\b(remember now|got it|i know)\b", heard, re.I):
        return "Go on then."
    return random.choice(["No rush, I'll wait. Just say it when it comes back to you.",
                          "Take your time, I'll keep it open."])
