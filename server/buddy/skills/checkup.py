"""The check-up file (buddy/checkup.py): add a note to it, or hear what needs work."""
from __future__ import annotations

from .. import intents
from ..checkup import Checkup
from .base import Reply


class CheckupSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "checkup", "description": "The user's check-up file about YOU (what needs fixing or improving). "
                                              "action add (note = their words, when they say something about you "
                                              "should be fixed or remembered for later work), read, or run (check "
                                              "today now).",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["add", "read", "run"]}, "note": {"type": "string"}},
                "required": ["action"]}}},
    ]

    def _checkup(self, action: str, note: str = "") -> str:
        page = Checkup(self.settings) if getattr(self, "checkup", None) is None else self.checkup
        if action == "add":
            if not note.strip():
                return "What should I put on the check-up?"
            page.add_note(note)
            return "Added to the check-up."
        work = page.write_today(self.now().replace(tzinfo=None))
        notes = page.notes()
        said = []
        if notes:
            said.append(f"You've got {len(notes)} on the list, the latest being: {notes[-1]}.")
        said.append("Today I'd work on: " + " ".join(work[:3]) if work else "Nothing stood out today.")
        return " ".join(said)

    async def tool_checkup(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        said = self._checkup(a.get("action", "read"), a.get("note", ""))
        return said, said, []

    async def intent_checkup(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        return Reply(self._checkup(it.args["action"], it.args.get("note", "")), intent="checkup")
