"""Coding by voice (Plans B, C and D, Buddy 2): the price first, a cheap plan, then a Claude Code style build; GitHub
repos; reading your files. The engines are buddy/coder.py, buddy/estimate.py, buddy/github.py and buddy/homefiles.py.

The rule Wells set: for ANY coding task Buddy says what it thinks it will cost and waits for a yes. It never just starts.
No model is called for a coding job before that yes (tests/test_coder.py proves it)."""
from __future__ import annotations

import re
from pathlib import Path

from .. import spend
from ..coder import CodeBoard
from ..github import GitHub, GitHubError, news_text
from ..homefiles import HomeFiles, NotAllowed
from ..jobboard import Refused
from ..llm import LLMError
from .base import NO, YES, Reply

SELF_NAMES = re.compile(r"^(buddy|yourself|itself|you|your ?self|your own code|your code|buddy'?s code|alexa buddy|alexa-buddy)$", re.I)
JUST_DO_IT = re.compile(r"\b(just (do|build|go ahead)|build it|go ahead and (do|build)|do it all|skip the plan|"
                        r"no need to (plan|ask))\b", re.I)
MODEL = re.compile(r"\b(sonnet|bigger|smarter|best)\b", re.I)
CHEAP = re.compile(r"\b(haiku|cheap|cheaper|cheapest)\b", re.I)

CODE_HOW = (
    "Write or change code, like Claude Code, in one of their projects or in Buddy itself (project \"buddy\"). ALWAYS use "
    "this for any coding request: it says the price first and waits for their yes, so just call it, don't ask first. "
    "start: task (what they want, in their words), project (a project name, \"buddy\" for your own code, or empty for the "
    "test folder), model (only if they named one: haiku or sonnet). Then: status (what it's doing), stop, keep (keep "
    "the finished change), undo (take the last change back out), live (put a change to your own code live: you restart), "
    "github (send the change to GitHub as a pull request), list.")


class CodingSkill:
    TOOLS = [
        {"type": "function", "function": {"name": "code", "description": CODE_HOW, "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["start", "status", "stop", "keep", "undo", "live", "github", "list"]},
            "task": {"type": "string"}, "project": {"type": "string"},
            "model": {"type": "string", "enum": ["haiku", "sonnet"]}}, "required": ["action"]}}},
        {"type": "function", "function": {"name": "github", "description": (
            "Their GitHub (signed in on this Mac): repos (list them), news (latest commits, pull requests and issues of one "
            "repo: name), get (download a repo to work on it and add it as a project, after their yes: name)."),
            "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["repos", "news", "get"]},
                                                            "name": {"type": "string"}}, "required": ["action"]}}},
        {"type": "function", "function": {"name": "files", "description": (
            "Their own files, read-only: find (files by name: query, and where if they said), list (what's in a folder: "
            "where, e.g. Downloads), read (a text file: path). Documents, Desktop, Downloads and projects only; never "
            "private things. To change files use the job or code tool."),
            "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["find", "list", "read"]},
                                                            "query": {"type": "string"}, "where": {"type": "string"},
                                                            "path": {"type": "string"}}, "required": ["action"]}}},
    ]

    # ---------- the engines ----------
    @property
    def coder(self) -> CodeBoard:
        if getattr(self, "_coder", None) is None:
            self._coder = CodeBoard(self.settings.data_dir, self.llm, self.settings, announce=self._code_announce,
                                    github=self.gh, on_change=getattr(self, "code_changed", None))
        return self._coder

    @property
    def gh(self) -> GitHub:
        if getattr(self, "_gh", None) is None:
            self._gh = GitHub()
        return self._gh

    @property
    def home_files(self) -> HomeFiles:
        extra = [Path(p) for p in (self.settings["projects"] or {}).values()]
        return HomeFiles(extra=extra)

    async def _code_announce(self, text: str, listen: bool = False, pending: dict | None = None) -> None:
        conv = getattr(self, "conv_for_jobs", None)
        if pending and conv is not None:
            conv.pending = pending
        if self.say_later is not None:
            await self.say_later(text, listen)

    def _where(self, project: str) -> tuple[str, Path, bool] | str:
        """(name, folder, is it Buddy itself) or the reason it can't be found."""
        p = (project or "").strip()
        if SELF_NAMES.match(p):
            return "buddy", Path(__file__).resolve().parents[2], True
        found = self.projects.resolve(p or "buddy test")
        if found is None:
            return f"I don't know a project called {p}. " + self.projects.list_text()
        return found[0], found[1], False

    # ---------- the code tool ----------
    async def tool_code(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        self.conv_for_jobs = conv
        act = a.get("action", "status")
        b = self.coder
        try:
            if act == "start":
                return self._code_start(str(a.get("task") or ""), str(a.get("project") or ""), a.get("model"), conv)
            if act == "list":
                jobs = sorted(b.jobs.values(), key=lambda j: -j["created"])[:5]
                said = ("Recent coding jobs: " + "; ".join(f"{j['task'][:50]} ({j['status'].replace('_', ' ')})" for j in jobs)
                        + ".") if jobs else "No coding jobs yet."
                return said, said, []
            job = b.latest()
            if job is None:
                return "no jobs", "I haven't done any coding jobs yet.", []
            if act == "status":
                said = b.status_text(job)
            elif act == "stop":
                b.stop(job)
                said = "Stopped. Nothing's been kept." if job.get("changed") else "Stopped."
            elif act == "keep":
                said = await b.keep(job) if not job["self"] else await b.install(job)
            elif act == "live":
                said = await b.install(job)
            elif act == "undo":
                said = await b.undo(job)
            elif act == "github":
                conv.pending = {"intent": "code_push", "job": job["id"]}
                said = (f"Send the change to GitHub as a pull request on the branch {job['branch']}? That makes it public "
                        "on GitHub; nothing gets merged until you do it.") if job.get("branch") else \
                    "That change isn't on a git branch, so there's nothing to send."
                if not job.get("branch"):
                    conv.pending = None
            else:
                return "error: unknown action", "", []
            return said, said, []
        except Refused as e:
            return f"refused: {e}", f"I can't: {e}.", []
        except GitHubError as e:
            return f"error: {e}", f"GitHub said no: {e}.", []

    def _code_start(self, task: str, project: str, model, conv) -> tuple[str, str, list]:
        if len(task.split()) < 3:
            return "need more", "What would you like me to change?", []
        where = self._where(project)
        if isinstance(where, str):
            return "unknown project", where, []
        name, root, is_self = where
        b = self.coder
        if b.busy():
            return "busy", "I'm already in the middle of a coding job. Ask me how it's going, or say stop.", []
        job = b.create(task, name, root, is_self=is_self, model=model)
        if model:
            job["model_chosen"] = True
        kind = job["estimate"]["kind"]
        if kind == "firmware":
            job["status"] = "refused"
            b.save(job)
            said = ("That's the desk unit's own program. I don't change the board by voice: it needs you at the Mac to "
                    "flash it. I've kept the idea on the code page.")
            return said, said, []
        if kind == "setting":
            job["status"] = "refused"
            b.save(job)
            return ("This is a setting, not code: use change_setting instead, for free.",
                    "", [])
        why = b.over_budget(job)
        if why:
            job["status"] = "refused"
            job["why"] = why
            b.save(job)
            said = f"I won't start that: {why}."
            return said, said, []
        target = "my own code" if is_self else f"{name}"
        size = {"small": "a small change", "medium": "a medium-sized change", "feature": "a new feature"}[kind]
        conv.pending = {"intent": "code_plan", "job": job["id"]}
        plan_cost = spend.say_money(job["estimate"]["plan_usd"]).replace("about ", "")
        said = (f"That's {size} to {target}. Planning it costs {plan_cost}, and building it should cost "
                f"{b.price_words(job)}. Shall I plan it?")
        return f"waiting for their yes (nothing spent): {said}", said, []

    # ---------- the yes or no ----------
    async def code_pending(self, text: str, conv, p: dict) -> Reply | None:
        self.conv_for_jobs = conv
        b = self.coder
        job = b.jobs.get(p.get("job"))
        if job is None:
            return None
        stage = p["intent"]
        yes, no = bool(YES.search(text)) or bool(JUST_DO_IT.search(text)), bool(NO.search(text))
        if not yes and not no:
            return None                       # something else: the job waits (nothing is spent while it waits)
        if no:
            if stage in ("code_plan", "code_build", "code_more"):
                job["status"] = "declined"
                b.save(job)
                return Reply("Okay, I won't. Nothing was spent." if not job["spent_usd"] else
                             f"Okay, I'll leave it. It cost {spend.say_money(job['spent_usd']).replace('about ', '')} so far.",
                             intent="code")
            return Reply("Okay, I'll leave it as it is." if stage != "code_keep" else
                         "Okay. It's on the code page if you change your mind.", intent="code")
        try:
            if stage == "code_plan":
                if MODEL.search(text):
                    job["estimate"]["model"], job["model_chosen"] = "sonnet", True
                elif CHEAP.search(text):
                    job["estimate"]["model"], job["model_chosen"] = "haiku", True
                first_max = job["estimate"]["usd_max"]
                await b.plan(job)
                said = b.plan_words(job)
                if JUST_DO_IT.search(text) and job["estimate"]["usd_max"] <= first_max * 1.2 and not job["plan"].get("unclear"):
                    b.start_build(job)
                    return Reply(said + " Building it now; I'll tell you when it's done.", intent="code")
                conv.pending = {"intent": "code_build", "job": job["id"]}
                return Reply(said + " Shall I build it?", intent="code", follow_up=True)
            if stage == "code_build":
                b.start_build(job)
                return Reply("On it. I'll tell you when it's done; the code page shows it as it goes.", intent="code")
            if stage == "code_more":
                await b.carry_on(job)
                return Reply("Carrying on.", intent="code")
            if stage == "code_keep":
                said = await (b.install(job) if job["self"] else b.keep(job))
                return Reply(said, intent="code")
            if stage == "code_push":
                url = await b.push(job)
                return Reply("The pull request is up on GitHub. It's on the code page too, and nothing is merged until "
                             "you merge it." if url else "It's on GitHub.", intent="code")
        except Refused as e:
            return Reply(f"I can't: {e}.", intent="code")
        except GitHubError as e:
            return Reply(f"GitHub said no: {e}.", intent="code")
        except LLMError as e:
            return Reply(f"I couldn't plan it just now: {e}.", intent="code")
        return None

    # ---------- GitHub ----------
    async def tool_github(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        act, name = a.get("action", "repos"), str(a.get("name") or "")
        try:
            if act == "repos":
                repos = await self.gh.repos(30)
                if not repos:
                    return "none", "There are no repos on your GitHub.", []
                names = ", ".join(r["name"] for r in repos[:12])
                said = f"You've got {len(repos)} repos. The most recent: {names}."
                return said + " (full list: " + "; ".join(f"{r['name']}: {r.get('description') or ''}" for r in repos) + ")", said, []
            if act == "news":
                n = await self.gh.news(name)
                said = news_text(n)
                return said + " Details: " + str(n)[:3000], said, []
            if act == "get":
                repo = await self.gh.find(name)
                if repo is None:
                    return "not found", f"I can't find a repo called {name} on your GitHub.", []
                conv.pending = {"intent": "repo_get", "name": repo["name"]}
                said = (f"Download {repo['name']} from GitHub into your BuddyProjects folder, and add it as a project? Then I "
                        "can review it or code on it.")
                return said, said, []
            return "error: unknown action", "", []
        except GitHubError as e:
            return f"error: {e}", f"I can't: {e}.", []

    async def repo_get_pending(self, text: str, conv, p: dict) -> Reply | None:
        if NO.search(text):
            return Reply("Okay, I'll leave it on GitHub.", intent="github")
        if not YES.search(text):
            return None
        try:
            dest = await self.gh.clone(p["name"])
            name = self.projects.add(p["name"], dest)
        except (GitHubError, ValueError) as e:
            return Reply(f"I couldn't: {e}.", intent="github")
        return Reply(f"Done. {p['name']} is in BuddyProjects and it's a project called {name}. What shall I do with it?",
                     intent="github", follow_up=True)

    # ---------- files ----------
    async def tool_files(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        act = a.get("action", "find")
        hf = self.home_files
        try:
            if act == "find":
                hits = hf.find(str(a.get("query") or ""), str(a.get("where") or ""))
                if not hits:
                    return "nothing found", "I couldn't find a file like that in Documents, Desktop or Downloads.", []
                listing = "; ".join(hf.show(h) for h in hits)
                return f"found: {listing}", "", []
            if act == "list":
                items = hf.list(str(a.get("where") or "Downloads"))
                return "in that folder (newest first): " + ", ".join(items) if items else "that folder is empty", "", []
            if act == "read":
                return "the file says:\n" + hf.read(str(a.get("path") or "")), "", []
            return "error: unknown action", "", []
        except NotAllowed as e:
            return f"refused: {e}", f"I can't: {e}.", []
