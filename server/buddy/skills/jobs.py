"""Jobs with a watcher (0.9) and Buddy knowing what they're doing (1.0). The engine is buddy/jobboard.py."""
from __future__ import annotations

import re

from .. import intents
from ..jobboard import JobBoard, Refused
from .base import Reply

HOW = ("Run look-only commands in their test folder and report back. You write the steps; a small program runs them "
       "(nothing costs while they run) and tells them when it's done. Allowed: ls, cat, head, tail, wc, du, df, grep, "
       "find, file, stat, sort, uniq, date. No pipes or redirects, nothing that changes files. Put `parallel` on "
       "steps that don't depend on each other. Also: status, plan, why (what step n did), edit (add/skip/remove a step, "
       "change the goal), pause, resume, stop, go (yes to a plan_first plan).")


class JobsSkill:
    TOOLS = [{"type": "function", "function": {
        "name": "job", "description": HOW,
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["start", "status", "plan", "why", "edit", "pause", "resume", "stop", "go"]},
            "goal": {"type": "string", "description": "start: what they want, in a few words"},
            "steps": {"type": "array", "description": "start: the steps, in order", "items": {"type": "object", "properties": {
                "text": {"type": "string", "description": "what this step does, in plain words"},
                "command": {"type": "string", "description": "the command to run, or empty for a note"},
                "parallel": {"type": "boolean"}, "long": {"type": "boolean"}}, "required": ["text"]}},
            "plan_first": {"type": "boolean", "description": "start: only plan, run when they say yes"},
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

    async def _job_announce(self, text: str) -> None:
        if self.say_later is not None:
            await self.say_later(text, False)

    async def tool_job(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        b = self.board
        action = a.get("action", "status")
        try:
            if action == "start":
                job = b.create(str(a.get("goal") or "that job"), list(a.get("steps") or []), bool(a.get("plan_first")))
                if job["status"] == "waiting_for_yes":
                    said = f"Here's the plan. {b.plan_text(job)} Want me to go?"
                    return said, said, []
                b.start(job["id"])
                return "started", f"On it. {len(job['steps'])} step{'s' if len(job['steps']) != 1 else ''}.", []
            job = b.latest()
            if job is None:
                return "no jobs", "I haven't got any jobs.", []
            if action == "status":
                s = b.status_text(job)
            elif action == "plan":
                s = b.plan_text(job)
            elif action == "why":
                s = b.why(job, int(a.get("n") or 0))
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
