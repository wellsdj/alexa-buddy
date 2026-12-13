"""What Buddy remembers about them."""
from __future__ import annotations

import time
from pathlib import Path

from .. import chats, intents
from .base import Reply


class MemorySkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "remember", "description": "Save a lasting fact or preference about the user.",
            "parameters": {"type": "object", "properties": {
                "text": {"type": "string", "description": "short third-person statement"},
                "category": {"type": "string", "enum": ["about_you", "people", "preferences", "routines", "plans", "other"]}},
                "required": ["text"]}}},
        {"type": "function", "function": {
            "name": "forget", "description": "Delete memories by id.",
            "parameters": {"type": "object", "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}}}, "required": ["ids"]}}},
        {"type": "function", "function": {
            "name": "update_memory", "description": "Rewrite one memory.",
            "parameters": {"type": "object", "properties": {
                "id": {"type": "integer"}, "text": {"type": "string"}}, "required": ["id", "text"]}}},
        {"type": "function", "function": {
            "name": "clear_memory", "description": "Erase all memories. Only after the user explicitly confirmed.",
            "parameters": {"type": "object", "properties": {"confirmed": {"type": "boolean"}}, "required": ["confirmed"]}}},
        {"type": "function", "function": {
            "name": "past_chats", "description": "Look back through earlier chats with them (every one is saved). Use "
                                                 "it when they mention something said before that you can't see now. "
                                                 "query = a few key words; day = today, yesterday or YYYY-MM-DD.",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "day": {"type": "string"}}}}},
    ]

    async def tool_past_chats(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        found = chats.search(Path(self.settings.data_dir) / "chats.jsonl", a.get("query", ""), a.get("day", ""),
                             self.now().replace(tzinfo=None))
        return found, "", []

    async def intent_new_chat(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        await self.end_conversation(conv)  # summarised and saved, then a clean page
        conv.pending, conv.cooking = None, ""
        return Reply("Right, fresh page.", intent="new_chat")

    async def tool_remember(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        m, created = self.memory.add(a["text"], a.get("category", "other"), pinned=True, source="user")
        return f"saved as #{m.id}", "Got it, I'll remember that." if created else "I already knew that, I've updated it.", []

    async def tool_forget(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        removed = self.memory.delete([int(i) for i in a.get("ids", [])])
        if not removed:
            return "error: no such id", "", []
        what = removed[0].text.rstrip(".") if len(removed) == 1 else f"{len(removed)} things"
        return "deleted", f"Okay, I've forgotten that: {what}." if len(removed) == 1 else f"Okay, I've forgotten {what}.", []

    async def tool_update_memory(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        m = self.memory.update(int(a["id"]), a["text"])
        return ("updated", f"Updated. It now says: {m.text}", []) if m else ("error: no such id", "", [])

    async def tool_clear_memory(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        if a.get("confirmed") and time.time() - conv.clear_requested < 120:
            n = self.memory.clear()
            (Path(self.settings.data_dir) / "chats.jsonl").unlink(missing_ok=True)
            conv.clear_requested = 0
            return "cleared", f"Done. I've wiped my memory, {n} things. There's a backup if you change your mind.", []
        conv.clear_requested = time.time()
        return "not cleared: ask the user to confirm they want everything erased", "", []

    async def intent_more(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        if conv.pager is None:
            return None
        text, nxt = self.memory.spoken_list(conv.pager)
        conv.pager = nxt
        return Reply(text, intent="more_memory")

    async def intent_memory_list(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        n = it.name
        text, nxt = self.memory.spoken_list(0)
        conv.pager = nxt
        return Reply(text, intent=n, follow_up=nxt is not None)
