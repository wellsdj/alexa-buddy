"""Saved notes and cooking mode."""
from __future__ import annotations


class KitchenSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "notes", "description": "Save something for the user to come back to (an ingredients list, a number, "
            "an idea, a list), or find, read or delete their saved notes. action: save (title + text), find (query, "
            "empty for all), delete (query).",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["save", "find", "delete"]}, "title": {"type": "string"},
                "text": {"type": "string"}, "query": {"type": "string"}}, "required": ["action"]}}},
        {"type": "function", "function": {
            "name": "cooking", "description": "Start (or stop) cooking mode when they're about to cook something: you "
            "then guide them through it step by step, ask what you need to know, and set timers for every timed step.",
            "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["start", "stop"]},
                                                            "dish": {"type": "string"}}, "required": ["action"]}}},
    ]

    async def tool_notes(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        from ..notes import Notes
        nb = Notes(self.settings.data_dir)
        act = a.get("action")
        if act == "save":
            n = nb.add(a.get("title", ""), a.get("text", ""))
            return f'saved "{n["title"]}"', f"Saved: {n['title']}.", []
        if act == "delete":
            k = nb.delete(a.get("query", ""))
            return f"deleted {k}", (f"Deleted {k} note{'s' if k != 1 else ''}." if k else "I couldn't find that one."), []
        found = nb.find(a.get("query", ""))
        if not found:
            return "no saved notes match", "", []
        return "\n".join(f"- {n['title']} (saved {n['saved']}): {n['text']}" for n in found[-10:]), "", []

    async def tool_cooking(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        if a.get("action") == "stop":
            conv.cooking = ""
            return "cooking mode off", "", []
        conv.cooking = a.get("dish", "") or "something"
        return ("cooking mode on: now guide them (see Cooking mode). Start by asking what you need: how many "
                "people, what they've got, oven or hob.", "", [])
