"""The progress website: add to "what's next" (or what's waiting on them) by voice, and it's on the page."""
from __future__ import annotations

from .. import intents
from ..progress import ProgressBoard, split_title
from .base import Reply


class ProgressSkill:
    TOOLS = [{"type": "function", "function": {
        "name": "progress", "description": (
            "The progress website (the page showing what's shipped, what's next and what's waiting on them). Add a "
            "new 'next' item (title, and any detail as text), add something for them to do (todo), move a next item "
            "to shipped (ship n), remove an item (remove, list + n), or read what's next. It shows on the page at once."),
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

    async def tool_progress(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        p = self.progress
        try:
            act = a.get("action")
            if act == "add_next":
                i = p.add("next", str(a.get("title") or ""), str(a.get("text") or ""), effect=str(a.get("effect") or ""))
                said = f"Added to what's next: {i['title']}. It's on the page."
            elif act == "add_todo":
                i = p.add("todo", str(a.get("title") or ""), str(a.get("text") or ""))
                said = f"Added to your list on the page: {i['title']}."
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

    async def intent_progress(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        p = self.progress
        if it.args.get("what") == "read":
            return Reply(p.read_next(), intent="progress")
        title, text = split_title(it.args.get("idea", ""))
        try:
            p.add("next", title, text)
        except ValueError as e:
            return Reply(f"I can't add that: {e}.", intent="progress")
        return Reply(f"Added to what's next: {title}. It's on the page now.", intent="progress")
