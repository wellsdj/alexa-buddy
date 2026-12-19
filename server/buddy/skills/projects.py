"""Real projects: which folders Buddy may work in, their BUDDY.MD, and code review with the right model (1.5)."""
from __future__ import annotations

import re
from pathlib import Path

from .. import intents, projects as pj
from ..jobboard import Refused
from .base import NO, YES, Reply

MODEL_WORDS = {"haiku": "Haiku (cheap)", "sonnet": "Sonnet 5.5", "groq": "the bigger Groq model (free)"}


class ProjectsSkill:
    TOOLS = [{"type": "function", "function": {
        "name": "project", "description": (
            "Their code projects: folders you may work in, each with an optional BUDDY.MD of their rules for you. "
            "list; add (name, and path if they gave one: you'll find the folder by name, and they say yes); remove; "
            "note (add a rule line to the project's BUDDY.MD); rules (read BUDDY.MD); review (read the project's code and "
            "say what's wrong or worth adding: `focus` says what to look for; it tells them if it's big and asks which "
            "model, so just call it). To change files or run tests there, use the job tool with `project`."),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["list", "add", "remove", "note", "rules", "review"]},
            "name": {"type": "string", "description": "the project's name"},
            "path": {"type": "string", "description": "add: the folder, if they said where it is"},
            "text": {"type": "string", "description": "note: the rule to add"},
            "focus": {"type": "string", "description": "review: what to look for (bugs, security, ideas, a file…)"},
            "only": {"type": "array", "items": {"type": "string"}, "description": "review: just these files or folders inside the project"}},
            "required": ["action"]}}}]

    @property
    def projects(self) -> pj.Projects:
        if self._projects is None:
            self._projects = pj.Projects(self.settings)
        return self._projects

    def _wire_runner(self) -> None:
        async def run(step, root):
            return await pj.run_model_step(step, root, llm=self.llm, groq=self.groq, settings=self.settings)
        self.board.runner = run

    # ---------- the tool ----------
    async def tool_project(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        act, name = a.get("action", "list"), str(a.get("name") or "")
        P = self.projects
        if act == "list":
            said = P.list_text()
            return said, said, []
        if act == "add":
            path = Path(a["path"]).expanduser() if a.get("path") else None
            if path is None:
                hits = P.locate(name)
                if not hits:
                    return "not found", f"I couldn't find a folder called {name}. Tell me where it is.", []
                if len(hits) > 1:
                    return "many", f"I found {len(hits)} folders called {name}. Tell me which one: " + "; ".join(str(h) for h in hits[:3]), []
                path = hits[0]
            try:
                path = P.check_path(path)
            except ValueError as e:
                return f"error: {e}", f"I can't use that: {e}.", []
            conv.pending = {"intent": "project_add", "name": name or path.name, "path": str(path)}
            said = f"Add {path.name} as a project? I'd be able to read it, and change it or run its tests after a plan you say yes to."
            return said, said, []
        found = P.resolve(name)
        if act == "remove":
            r = P.remove(name)
            said = f"Okay, {r} is no longer a project." if r else f"I don't have a project called {name}."
            return said, said, []
        if found is None:
            said = f"I don't know a project called {name}. " + P.list_text()
            return said, said, []
        pname, root = found
        if act == "rules":
            text = pj.notes(root)
            said = f"{pname}'s rules: {text}" if text else f"{pname} has no BUDDY.MD yet. Tell me a rule and I'll start one."
            return said, said, []
        if act == "note":
            try:
                fn = pj.add_note(root, str(a.get("text") or ""))
            except (ValueError, OSError) as e:
                return f"error: {e}", f"I couldn't write that: {e}.", []
            said = f"Added to {fn} in {pname}."
            return said, said, []
        return await self._review(pname, root, str(a.get("focus") or ""), list(a.get("only") or []), conv)

    # ---------- review: size first, then the model ----------
    async def _review(self, pname: str, root: Path, focus: str, only: list[str], conv) -> tuple[str, str, list]:
        files, total = pj.gather(root, only or None)
        if not files:
            said = f"I couldn't find any code to read in {pname}."
            return said, said, []
        size = pj.size_up(total)
        if size == "toobig":
            said = (f"That's too big to review in one go: {pj.words(total)} across {len(files)} files. "
                    "Tell me a folder or a few files inside it and I'll look at those.")
            return said, said, []
        if size == "big":
            conv.pending = {"intent": "model_choice", "project": pname, "focus": focus, "only": only}
            said = (f"That's a big one: {pj.words(total)} across {len(files)} files. "
                    "Want Sonnet 5.5, the bigger free Groq model, or stay with cheap Haiku?")
            return said, said, []
        return self._start_review(pname, root, focus, files, "haiku", total)

    def _start_review(self, pname: str, root: Path, focus: str, files: list[str], model: str, total: int):
        self._wire_runner()
        ask = focus or "Review this code: find flaws, risks and bugs, and suggest one thing worth adding."
        step = {"text": f"review {pname} with {model}", "think": ask, "attach": files[:60], "model": model, "words": 150}
        try:
            job = self.board.create(f"review {pname}", [step], root=root, project=pname)
        except Refused as e:
            said = f"I can't start that: {e}."
            return said, said, []
        self.board.start(job["id"])
        said = f"Reviewing {pname} ({pj.words(total)}) with {MODEL_WORDS[model]}. I'll tell you when it's done."
        return "started: " + said, said, []

    async def model_pending(self, text: str, conv, p: dict) -> Reply | None:
        conv.pending = None
        model = pj.pick_model(text)
        found = self.projects.resolve(p["project"])
        if found is None:
            return None
        if model is None:
            if NO.search(text):
                return Reply("Okay, I won't review it.", intent="project")
            model = "sonnet"          # a big job: the bigger Claude, unless they said otherwise
        pname, root = found
        files, total = pj.gather(root, p.get("only") or None)
        _, said, _ = self._start_review(pname, root, p.get("focus") or "", files, model, total)
        return Reply(said, intent="project")

    async def project_add_pending(self, text: str, conv, p: dict) -> Reply | None:
        conv.pending = None
        if YES.search(text):
            try:
                n = self.projects.add(p["name"], Path(p["path"]))
            except ValueError as e:
                return Reply(f"I couldn't add it: {e}.", intent="project")
            return Reply(f"Done. {n} is a project. Tell me a rule and I'll put it in its BUDDY.MD.", intent="project")
        if NO.search(text):
            return Reply("Okay, I won't add it.", intent="project")
        return None

    # ---------- quick commands (no Claude) ----------
    async def intent_project(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        if it.args.get("what") == "list":
            return Reply(self.projects.list_text(), intent="project")
        found = self.projects.resolve(it.args.get("name", ""))
        if found is None:
            return None                       # Claude can work out which project they mean
        r, said, _ = await self._review(found[0], found[1], it.args.get("focus", ""), [], conv)
        return Reply(said, intent="project")
