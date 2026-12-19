"""Jobs with a watcher (0.9) and Buddy knowing what they're doing (1.0). The engine is buddy/jobboard.py."""
from __future__ import annotations

import re

from .. import intents, projects
from ..jobboard import JobBoard, Refused
from .base import Reply

HOW = ("Writing or fixing code is the code tool, not this (it prices it first). This one runs fixed commands in their test folder (~/BuddyTest) and reports back: housekeeping, look-ups, running tests. You write the steps; a small program runs "
       "them (nothing costs while they run) and tells them when it's done. Look: ls, cat, head, tail, wc, du, df, grep, "
       "find, file, stat, sort, uniq, date. Change things (always planned and agreed first): mkdir, touch, cp, mv, "
       "write FILE TEXT (a new file), append FILE TEXT, replace FILE OLD NEW (one exact change, backed up), trash PATH (to the Trash, never a real delete). In a project: "
       "git status/diff/log/show/branch, git add, git commit -m MSG, pytest, python3 -m pytest, npm test; never push. No pipes or "
       "redirects. Give a step a `verify` look-command (and `expect` text) so it only counts as done when it checks "
       "out, and `sub` lines for its small to-dos. Put `parallel` on steps that don't depend on each other. Also: "
       "status, plan, why (what step n did), details (step n's sub-steps), edit, pause, resume, stop, go.")


class JobsSkill:
    TOOLS = [{"type": "function", "function": {
        "name": "job", "description": HOW,
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["start", "status", "plan", "why", "details", "edit", "pause", "resume", "stop", "go"]},
            "goal": {"type": "string", "description": "start: what they want, in a few words"},
            "steps": {"type": "array", "description": "start: the steps, in order", "items": {"type": "object", "properties": {
                "text": {"type": "string", "description": "what this step does, in plain words"},
                "command": {"type": "string", "description": "the command to run, or empty for a note"},
                "parallel": {"type": "boolean"}, "long": {"type": "boolean"},
                "verify": {"type": "string", "description": "a look-only command that must succeed for the step to count"},
                "expect": {"type": "string", "description": "text the check must print"},
                "sub": {"type": "array", "items": {"type": "string"}, "description": "this step's small to-dos"}},
                "required": ["text"]}},
            "plan_first": {"type": "boolean", "description": "start: only plan, run when they say yes"},
            "project": {"type": "string", "description": "start: the name of one of their projects (see the project tool) to work in instead of the test folder"},
            "op": {"type": "string", "enum": ["add", "skip", "remove", "goal"], "description": "edit: what to change"},
            "n": {"type": "integer", "description": "the step number (from 1)"},
            "text": {"type": "string"}, "command": {"type": "string"}},
            "required": ["action"]}}}]

    @property
    def board(self) -> JobBoard:
        if self._board is None:
            self._board = JobBoard(self.settings.data_dir, announce=self._job_announce)
            self._board.recover()
        return self._board

    async def _job_announce(self, text: str, listen: bool = False) -> None:
        if self.say_later is not None:
            await self.say_later(text, listen)

    async def tool_job(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        b = self.board
        action = a.get("action", "status")
        try:
            if action == "start":
                root, pname, rules = None, "", ""
                if a.get("project"):
                    found = self.projects.resolve(str(a["project"]))
                    if found is None:
                        return "unknown project", f"I don't know a project called {a['project']}. " + self.projects.list_text(), []
                    pname, root = found
                    rules = projects.notes(root)
                job = b.create(str(a.get("goal") or "that job"), list(a.get("steps") or []), bool(a.get("plan_first")),
                               root=root, project=pname)
                if job["status"] == "waiting_for_yes":
                    said = "Here's the plan. " + b.dry_run_text(job)
                    conv.pending = {"intent": "job_go", "job": job["id"]}
                    return said + (f" (Project rules, BUDDY.MD: {rules})" if rules else ""), said, []
                b.start(job["id"])
                return ("started" + (f". The project's own rules (BUDDY.MD), follow them: {rules}" if rules else "")), f"On it. {len(job['steps'])} step{'s' if len(job['steps']) != 1 else ''}.", []
            job = b.latest()
            if job is None:
                return "no jobs", "I haven't got any jobs.", []
            if action == "status":
                s = b.status_text(job)
            elif action == "plan":
                s = b.plan_text(job)
            elif action == "why":
                s = b.why(job, int(a.get("n") or 0))
            elif action == "details":
                s = b.details(job, int(a.get("n") or 0))
            elif action == "edit":
                b.edit(job["id"], str(a.get("op") or ""), int(a.get("n") or 0), str(a.get("text") or ""),
                       str(a.get("command") or ""), str(a.get("goal") or ""))
                s = "Changed. " + b.plan_text(job)
            elif action == "pause":
                b.pause(job["id"]); s = "Paused."
            elif action in ("resume", "go"):
                b.go(job["id"]); s = "Carrying on."
            elif action == "stop":
                b.stop(job["id"]); s = "Stopped."
            else:
                return "error: unknown action", "", []
            return s, s, []
        except Refused as e:
            return f"refused: {e}", f"I can't do that: {e}.", []
        except KeyError:
            return "error: no such job", "", []

    async def job_go_pending(self, text: str, conv, p: dict) -> Reply | None:
        """They were asked "want me to go?" after a plan."""
        from .base import NO, YES
        b = self._board
        job = b.jobs.get(p.get("job")) if b else None
        if job is None or job["status"] != "waiting_for_yes":
            return None
        if YES.search(text):
            b.go(job["id"])
            return Reply("On it.", intent="job_status")
        if NO.search(text):
            b.stop(job["id"])
            return Reply("Okay, I won't. Nothing was changed.", intent="job_status")
        conv.pending = p                     # something else was said: keep waiting for the yes or no
        return None

    # Quick answers from the record, no Claude: only when there's a job to talk about.
    async def intent_job_status(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        if not self._board or not self._board.jobs:
            return None
        b = self._board
        job = b.latest()
        what = it.args.get("what")
        if what == "plan":
            return Reply(b.plan_text(job), intent="job_status")
        if what in ("pause", "resume", "stop"):
            if job["status"] in ("done", "failed", "stopped"):
                return Reply("That job has already finished.", intent="job_status")
            try:
                {"pause": b.pause, "resume": b.go, "stop": b.stop}[what](job["id"])
            except Refused as e:
                return Reply(f"I can't do that: {e}.", intent="job_status")
            return Reply({"pause": "Paused.", "resume": "Carrying on.", "stop": "Stopped."}[what], intent="job_status")
        return Reply(b.status_text(job), intent="job_status")
