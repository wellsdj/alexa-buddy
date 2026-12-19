"""Skills (1.1): what Buddy can be taught and asked to run. The files are buddy/skillbook.py's."""
from __future__ import annotations

import random
import re

from .. import intents
from ..skillbook import Skillbook, clean_name
from .base import NO, YES, Reply


class SkillbookSkill:
    TOOLS = [{"type": "function", "function": {
        "name": "skill", "description": (
            "Skills are saved know-how. use: get a skill's instructions and follow them for this request. teach: save "
            "a new skill (name, a one-line description, and the steps in their words). change: replace a skill's "
            "instructions. forget: remove one (a backup is kept). list / show: say what you know. A skill can never "
            "give you more power than you already have."),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["use", "teach", "change", "forget", "list", "show"]},
            "name": {"type": "string"}, "description": {"type": "string"},
            "steps": {"type": "string", "description": "what the skill should do, in plain words"}},
            "required": ["action"]}}}]

    @property
    def skillbook(self) -> Skillbook:
        if self._skillbook is None:
            self._skillbook = Skillbook(self.settings.data_dir)
        return self._skillbook

    async def tool_skill(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        sb = self.skillbook
        action = a.get("action", "list")
        name = str(a.get("name") or "")
        if action == "list":
            said = sb.list_text()
            return said, said, []
        if action in ("teach", "change"):
            try:
                s = sb.teach(name, str(a.get("description") or ""), str(a.get("steps") or ""))
            except ValueError as e:
                return f"error: {e}", "", []
            said = f"Got it. I've {'updated' if action == 'change' else 'learnt'} {s['name']}."
            return said, said, []
        s = sb.find(name)
        if s is None:
            return ("no such skill", f"I don't know a skill called {name}." if name else "Which skill?", [])
        if action == "forget":
            sb.forget(s["name"])
            said = f"Okay, I've forgotten {s['name']}. I kept a backup in case."
            return said, said, []
        if action == "show":
            return s["body"], f"{s['name']}: {s['description']}", []
        sb.used(s["name"])
        first = "" if s.get("status") == "trusted" else " (A taught skill: say what you're doing as you go.)"
        return f"Skill {s['name']}: {s['body']}{first}", "", []

    # ---------- quick commands (no Claude) ----------
    async def intent_skill(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        sb = self.skillbook
        what, name = it.args.get("what"), it.args.get("name", "")
        if what == "list":
            return Reply(sb.list_text(), intent="skill")
        s = sb.find(name)
        if what == "run":
            if s:
                return None            # known: Claude runs it with the skill tool (it can see the catalog)
            conv.pending = {"intent": "teach_skill", "name": clean_name(name)}
            return Reply(f"I don't know a skill called {clean_name(name)}. Want to teach me? Just tell me what it "
                         "should do.", intent="skill", follow_up=True)
        if s is None:
            return Reply(f"I don't know a skill called {clean_name(name)}.", intent="skill")
        if what == "show":
            return Reply(f"{s['name']}: {s['description']}. {s['body'][:300]}", intent="skill")
        if what == "forget":
            sb.forget(s["name"])
            return Reply(f"Okay, I've forgotten {s['name']}. I kept a backup in case.", intent="skill")
        return None

    async def habit_pending(self, text: str, conv, p: dict) -> Reply | None:
        """They were asked "want me to save that as a skill?" after asking the same thing three times."""
        from ..habits import skill_name
        conv.pending = None
        if YES.search(text):
            name = skill_name(p["example"])
            s = self.skillbook.teach(name, "Something you ask for often",
                                     f'When they ask something like "{p["example"]}", do it the way you did before: '
                                     "short, spoken, and use your tools if it needs them.", taught_by="a habit")
            self.habits.saved(p["key"])
            return Reply(f"Saved as {s['name']}. Say \"change skill {s['name']}\" to tell me how it should go.", intent="skill")
        if NO.search(text):
            self.habits.declined(p["key"])
            return Reply("Okay, I won't ask about that one again.", intent="skill")
        return None            # something else was said: carry on as normal (it was asked once, so it won't repeat)

    async def teach_pending(self, text: str, conv, p: dict) -> Reply | None:
        """They answered "want to teach me?": the next thing they say is what the skill does."""
        conv.pending = None
        if NO.search(text) and len(text.split()) <= 4:
            return Reply(random.choice(["Okay, no problem.", "Fine, never mind."]), intent="skill")
        steps = re.sub(r"^\W*(yes|yeah|yep|sure|okay|ok)[ ,.]+", "", text.strip(), flags=re.I)
        if len(steps.split()) < 3:
            return None
        s = self.skillbook.teach(p["name"], steps.split(".")[0][:100], steps)
        return Reply(f"Got it. {s['name']} means: {steps[:200]}. I'll say what I'm doing the first time, "
                     "then I'll just know it.", intent="skill")
