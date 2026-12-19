"""The coder (Plans B and C, Buddy 2): Buddy writing code the way Claude Code does, with the price said first.

How a coding job goes:
  1. estimate (free, estimate.py) -> Buddy says the price and asks "shall I plan it?";
  2. plan (one cheap Haiku call, only a few excerpts of code) -> a sharper price -> "shall I build it?";
  3. build: a loop like Claude Code's. The model looks (list, search, read), changes one exact spot at a time (edit,
     with a diff), runs the tests, reads what came back, fixes, and says when it's done. Buddy's own code runs every
     tool: there's no free shell, nothing outside the project, no secrets, no deleting, no network;
  4. it works on a copy: in a git project its own worktree and branch (buddy/...), so your files are untouched until
     you say "keep it"; in a folder without git, every file is backed up before it's changed;
  5. "keep it" (a project) or "put it live" (Buddy itself: copied in, restarted, and put back automatically if Buddy
     doesn't come back healthy), "undo that", and "send it to GitHub" (a pull request, after a yes).
Caps: the job stops and asks at 1.5 times the price it said, a daily coding budget, 30 steps, 15 minutes, 400 changed
lines. Protected files (the price gate, the allow-lists, the safety rules, secrets, firmware) can't be changed by voice.
Everything a job does is in data/code/<id>/ (job.json and log.jsonl), and shown live on the /coder page.
"""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
import os
import re
import shlex
import shutil
import sys
import time
from datetime import date
from pathlib import Path

from . import estimate as est_mod
from . import spend
from .jobboard import SENSITIVE, Refused, _clean_env, _inside, check_command, trash_dir
from .llm import LLMError, parse_json_loose
from .projects import SKIP_DIRS, notes as project_notes

log = logging.getLogger("buddy.coder")

SELF_REPO = "https://github.com/wellsdj/alexa-buddy"
# Buddy's own files it may propose changes to but never change by voice: the price gate, the allow-lists, the safety
# rules, the keys, the installer and the board. Paths are inside the repo's server/ folder unless they start with "../".
PROTECTED = ("buddy/coder.py", "buddy/estimate.py", "buddy/jobboard.py", "buddy/projects.py", "buddy/github.py",
             "buddy/homefiles.py", "buddy/spend.py", "buddy/config.py", "buddy/claude.py", "buddy/llm.py",
             "buddy/skills/coding.py", "buddy/wakeguard.py", "tests/test_coder.py", "tests/test_estimate.py",
             "tests/test_firmware_rules.py", "tests/conftest.py", "requirements.txt", "run.sh", "autostart.sh", "_env.sh",
             "../install.sh", "../CLAUDE.md", "../firmware/", "../.github/")
MAX_TURNS = 30
MAX_SECONDS = 900
MAX_CHANGED_LINES = 400
RUN_S = 60
TEST_S = 240
SELF_TEST_S = 480
OUT_TAIL = 6000
READ_LIMIT = 250
ACTIVE = {"estimated", "planning", "planned", "building", "over_budget"}

TOOLS = [
    {"type": "function", "function": {"name": "list_files", "description": "Folders and files under a folder of the project (two levels).",
     "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "folder, default the project"}}}}},
    {"type": "function", "function": {"name": "search", "description": "Find text (a regular expression) in the project's files. Returns file:line: text.",
     "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string", "description": "only under this folder or file"}},
                    "required": ["pattern"]}}},
    {"type": "function", "function": {"name": "read_file", "description": "A file with line numbers. Long files: give offset (first line) and limit (how many lines).",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}},
                    "required": ["path"]}}},
    {"type": "function", "function": {"name": "edit_file", "description": "Replace old_text with new_text in a file. old_text must appear exactly once (copy it from read_file without the line numbers). Returns the diff.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}},
                    "required": ["path", "old_text", "new_text"]}}},
    {"type": "function", "function": {"name": "write_file", "description": "Create a NEW file (not for changing an existing one: use edit_file).",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "run", "description": (
        "Run one command in the project folder and see its output: the tests (python3 -m pytest -q [path] [-k name] [-x], pytest, "
        "npm test), git status / diff / log / show, python3 file.py, node file.js, or a look (ls, cat, grep, wc, head, tail, find). "
        "No pipes, no installing, no network, no deleting."),
     "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
    {"type": "function", "function": {"name": "todo", "description": "Your to-do list for this job (shown to the owner). Send the whole list each time.",
     "parameters": {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {
         "text": {"type": "string"}, "done": {"type": "boolean"}}, "required": ["text"]}}}, "required": ["items"]}}},
    {"type": "function", "function": {"name": "done", "description": "Finish: what you changed in one or two plain sentences, and whether the tests pass.",
     "parameters": {"type": "object", "properties": {"summary": {"type": "string"}, "tests_pass": {"type": "boolean"}},
                    "required": ["summary"]}}, "cache": True},
]

BUILD_SYSTEM = """You are Buddy's coder. You change code in one project folder, working like Claude Code: look before you change, small steps, check your work.
The owner hears one short sentence at the end; everything else is shown on a web page, so don't chat.

How to work:
- Start with a short to-do list (todo). Find the code (search, list_files), read what you will change (read_file).
- Change files with edit_file: old_text copied exactly from the file, appearing once. New files with write_file.
- Keep the change as small as the task allows, in the project's own style. Follow the project's rules below.
- If the project has tests, add or update a test for what you changed, then run the relevant tests. Fix what fails.
- Finish with done: what changed, in plain words, and whether the tests pass. If you can't do it safely, call done and say why.
Rules: stay in the project folder; never touch secrets (.env, keys, passwords); never delete files; no network; don't install anything.
You have about {turns} steps and a budget, so don't re-read files you've already seen."""

PLAN_SYSTEM = """You plan a code change for a small coding agent that works like Claude Code. You only see a few excerpts, so name the files you'd expect to change.
Reply with JSON only:
{"summary": "one plain sentence a non-programmer understands", "steps": ["short step", ...], "files": ["path/relative/to/project", ...],
 "size": "small" | "medium" | "feature", "risk": "low" | "medium" | "high", "unclear": "a question to ask the owner first, or empty"}
small: a wording or one-spot change. medium: a few spots in one or two files. feature: something new over several files."""


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (s[:40].rstrip("-") or "change")


def is_protected(rel: str) -> bool:
    rel = rel.replace("\\", "/").lstrip("./") if not rel.startswith("../") else rel
    return any(rel == p or (p.endswith("/") and rel.startswith(p)) for p in PROTECTED)


async def sh(argv: list[str], cwd: Path, timeout: float = 60, env: dict | None = None) -> tuple[int, str]:
    try:
        p = await asyncio.create_subprocess_exec(*argv, cwd=str(cwd), env=env or _clean_env(),
                                                 stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    except OSError as e:
        return 126, str(e)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(p.pid, 9)
        except OSError:
            p.kill()
        return 124, f"(stopped after {int(timeout)} s: it took too long)"
    return p.returncode or 0, out.decode("utf-8", "replace")


def _git(*args: str) -> list[str]:
    return ["git", "-c", "user.name=Buddy", "-c", "user.email=buddy@localhost", "-c", "commit.gpgsign=false", *args]


class CodeBoard:
    def __init__(self, data_dir, llm, settings, announce=None, github=None, on_change=None, buddy_home: Path | None = None):
        self.data_dir = Path(data_dir)
        self.dir = self.data_dir / "code"
        self.llm = llm
        self.settings = settings
        self.announce = announce            # async (text, listen) -> None
        self.github = github
        self.on_change = on_change          # (job) -> None: the web page and the UI hear about it
        self.buddy_home = buddy_home or self.data_dir.parent.parent
        self.jobs: dict[str, dict] = {}
        self.tasks: dict[str, asyncio.Task] = {}
        self._load()

    # ---------- the record ----------
    def _load(self) -> None:
        if not self.dir.is_dir():
            return
        for d in sorted(self.dir.iterdir()):
            try:
                job = json.loads((d / "job.json").read_text())
            except (OSError, ValueError):
                continue
            if job.get("status") in ("planning", "building"):
                job["status"] = "stopped"           # Buddy restarted mid-job: nothing runs on by itself
                job["why"] = "Buddy restarted while it was working"
            self.jobs[job["id"]] = job

    def save(self, job: dict) -> None:
        d = self.dir / job["id"]
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "job.json.tmp"
        tmp.write_text(json.dumps(job, indent=1))
        tmp.replace(d / "job.json")
        if self.on_change:
            try:
                self.on_change(job)
            except Exception:  # noqa: BLE001
                pass

    def log(self, job: dict, kind: str, **data) -> None:
        d = self.dir / job["id"]
        d.mkdir(parents=True, exist_ok=True)
        with (d / "log.jsonl").open("a") as f:
            f.write(json.dumps({"t": round(time.time(), 2), "kind": kind, **data}) + "\n")
        if self.on_change:
            try:
                self.on_change(job)
            except Exception:  # noqa: BLE001
                pass

    def events(self, job_id: str, since: int = 0) -> list[dict]:
        try:
            lines = (self.dir / job_id / "log.jsonl").read_text().splitlines()
        except OSError:
            return []
        return [json.loads(x) for x in lines[since:] if x.strip()]

    def latest(self) -> dict | None:
        return max(self.jobs.values(), key=lambda j: j["created"], default=None)

    def busy(self) -> dict | None:
        return next((j for j in self.jobs.values() if j["status"] in ("planning", "building")), None)

    def spent_today_gbp(self) -> float:
        today = date.today().isoformat()
        return sum(j.get("spent_usd", 0) for j in self.jobs.values() if j.get("day") == today) * spend.USD_TO_GBP

    # ---------- 1. the price (free) ----------
    def create(self, task: str, project: str, root: Path, *, is_self: bool = False, model: str | None = None) -> dict:
        est = est_mod.estimate(task, root, model=model, data_dir=self.data_dir)
        jid = time.strftime("%m%d-%H%M%S") + f"-{len(self.jobs) % 100:02d}"
        job = {"id": jid, "task": task.strip()[:600], "project": project, "root": str(root), "self": is_self,
               "status": "estimated", "estimate": est.as_dict(), "plan": None, "spent_usd": 0.0, "created": time.time(),
               "day": date.today().isoformat(), "todo": [], "changed": [], "summary": "", "tests": None,
               "branch": "", "work": "", "base": "", "git": False, "cap_usd": est.usd_max}
        self.jobs[jid] = job
        self.save(job)
        self.log(job, "estimate", text=f"Estimated {est.kind} job on {est.model}: ${est.usd:.4f} (stops at ${est.usd_max:.4f})",
                 files=est.files)
        return job

    def price_words(self, job: dict) -> str:
        e = est_mod.Estimate(**job["estimate"])
        return e.say()

    def over_budget(self, job: dict, voice: bool = True) -> str:
        """Why this job can't go ahead (by voice, or at all), or ""."""
        left = float(self.settings.get("coding_daily_budget_gbp", 2.0)) - self.spent_today_gbp()
        need = job["estimate"]["usd_max"] * spend.USD_TO_GBP
        if need > left:
            return (f"that could cost up to {spend.say_money(job['estimate']['usd_max']).replace('about ', '')}, and "
                    f"there's only {spend.say_money(max(left, 0) / spend.USD_TO_GBP).replace('about ', '')} left of today's coding budget")
        if voice and need > float(self.settings.get("coding_task_max_gbp", 1.5)):
            return "that's bigger than I'm allowed to start by voice; start it from the code page on the Mac"
        return ""

    # ---------- 2. the plan (one cheap call) ----------
    async def plan(self, job: dict) -> dict:
        root = Path(job["root"])
        job["status"] = "planning"
        self.save(job)
        files = est_mod.likely_files(root, job["task"], 8)
        rules = self._rules(root, job["self"])[:1500]
        excerpts = self._excerpts(root, [f for f, _ in files[:4]], est_mod.keywords(job["task"]))
        prompt = (f"Task: {job['task']}\n\nProject rules (extract):\n{rules or '(none)'}\n\n"
                  f"Likely files (size in characters):\n" + "\n".join(f"- {f} ({n})" for f, n in files) +
                  f"\n\nExcerpts:\n{excerpts}")
        t0 = time.monotonic()
        try:
            res = await self.llm.chat([{"role": "system", "content": PLAN_SYSTEM}, {"role": "user", "content": prompt}],
                                      tier="fast", json_mode=True, max_tokens=800, kind="code")
        except LLMError as e:
            job["status"] = "failed"
            job["why"] = f"the planning call failed: {e}"
            self.save(job)
            raise
        cost = spend.cost_usd(res.model, res.usage)
        job["spent_usd"] += cost
        plan = parse_json_loose(res.content) or {}
        if not isinstance(plan, dict) or not plan.get("summary"):
            plan = {"summary": job["task"], "steps": [], "files": [f for f, _ in files[:3]], "size": job["estimate"]["kind"]}
        size = plan.get("size") if plan.get("size") in est_mod.SIZES else job["estimate"]["kind"]
        known = {f: n for f, n in files}
        pfiles = []
        for f in plan.get("files") or []:
            f = str(f).strip().lstrip("./")
            p = root / f
            if f in known:
                pfiles.append((f, known[f]))
            elif p.is_file():
                pfiles.append((f, p.stat().st_size))
        model = job["estimate"]["model"] if job.get("model_chosen") else ("sonnet" if size == "feature" else "haiku")
        new = est_mod.estimate(job["task"], root, model=model, kind=size, files=pfiles or files[:4], data_dir=self.data_dir)
        job["plan"] = {"summary": str(plan.get("summary"))[:300], "steps": [str(s)[:200] for s in (plan.get("steps") or [])][:12],
                       "files": [f for f, _ in pfiles][:10], "risk": str(plan.get("risk") or ""),
                       "unclear": str(plan.get("unclear") or "")[:300], "cost_usd": cost, "ms": int((time.monotonic() - t0) * 1000)}
        job["estimate"] = new.as_dict()
        job["cap_usd"] = new.usd_max + job["spent_usd"]
        job["status"] = "planned"
        self.save(job)
        self.log(job, "plan", text=job["plan"]["summary"], steps=job["plan"]["steps"], files=job["plan"]["files"],
                 cost=round(cost, 5), estimate=round(new.usd, 5))
        return job

    def plan_words(self, job: dict) -> str:
        p = job["plan"] or {}
        files = p.get("files") or []
        where = (f"changing {Path(files[0]).name}" + (f" and {len(files) - 1} more file{'s' if len(files) > 2 else ''}"
                                                       if len(files) > 1 else "")) if files else ""
        steps = len(p.get("steps") or [])
        bits = [f"Here's the plan: {p.get('summary', job['task']).rstrip('.')}."]
        if steps or where:
            bits.append(" ".join(x for x in (f"{steps} steps" if steps else "", where) if x).strip().capitalize() + ".")
        if p.get("unclear"):
            bits.append(f"One thing I'm not sure about: {p['unclear'].rstrip('?')}?")
        bits.append(f"Building it should cost {self.price_words(job)}.")
        return " ".join(bits)

    def _rules(self, root: Path, is_self: bool) -> str:
        text = project_notes(root)
        if not text:
            for name in ("CLAUDE.md", "../CLAUDE.md", "AGENTS.md"):
                p = root / name
                if p.is_file():
                    try:
                        text = p.read_text(errors="replace")
                    except OSError:
                        continue
                    break
        return text[:4000]

    def _excerpts(self, root: Path, files: list[str], keys: list[str], cap: int = 9000) -> str:
        out, total = [], 0
        for rel in files:
            try:
                lines = (root / rel).read_text(errors="replace").splitlines()
            except OSError:
                continue
            hits = [i for i, line in enumerate(lines) if any(k in line.lower() for k in keys)][:6]
            if not hits:
                hits = [0]
            keep: set[int] = set()
            for i in hits:
                keep.update(range(max(0, i - 5), min(len(lines), i + 6)))
            chunk = [f"=== {rel} ({len(lines)} lines) ==="]
            last = -2
            for i in sorted(keep):
                if i != last + 1:
                    chunk.append("...")
                chunk.append(f"{i + 1}: {lines[i][:160]}")
                last = i
            text = "\n".join(chunk)
            if total + len(text) > cap:
                break
            out.append(text)
            total += len(text)
        return "\n\n".join(out)

    # ---------- 3. the build ----------
    def start_build(self, job: dict) -> None:
        other = self.busy()
        if other and other["id"] != job["id"]:
            raise Refused("I'm already working on another coding job")
        if job["status"] not in ("planned", "estimated", "over_budget"):
            raise Refused("that job isn't waiting to be built")
        if job["status"] != "over_budget":
            why = self.over_budget(job, voice=False)
            if why:
                raise Refused(why)
        job["status"] = "building"
        job["started"] = time.time()
        self.save(job)
        self.tasks[job["id"]] = asyncio.get_running_loop().create_task(self._build_safely(job))

    def stop(self, job: dict) -> None:
        t = self.tasks.get(job["id"])
        if t and not t.done():
            t.cancel()
        if job["status"] in ACTIVE:
            job["status"] = "stopped"
            job["why"] = "you stopped it"
            self.save(job)

    async def _build_safely(self, job: dict) -> None:
        try:
            await self._build(job)
        except asyncio.CancelledError:
            job["status"] = "stopped"
            self.save(job)
            self.log(job, "stopped", text="Stopped.")
        except Exception as e:  # noqa: BLE001 - a broken job must never take Buddy down
            log.exception("coding job failed")
            job["status"] = "failed"
            job["why"] = str(e)[:300]
            self.save(job)
            self.log(job, "error", text=str(e)[:500])
            await self._say(f"The coding job stopped with a problem: {str(e)[:120]}.")

    async def _setup(self, job: dict) -> Path:
        """The folder the model works in: a git worktree on its own branch, or the project itself with backups."""
        root = Path(job["root"]).resolve()
        work_dir = self.dir / job["id"] / "work"
        if job.get("work") and Path(job["work"]).exists():      # carrying on after a pause: the same copy
            return (Path(job["work"]) / job.get("sub", "")) if job.get("git") else root
        if job["self"]:
            repo = await self._self_repo()
            branch = f"buddy/{slug(job['task'])}-{job['id'][-5:]}"
            code, out = await sh(_git("worktree", "add", "-b", branch, str(work_dir), "origin/main"), repo, 60)
            if code != 0:
                raise RuntimeError(f"couldn't make a copy of my code to work on: {out[-200:]}")
            code, base = await sh(["git", "rev-parse", "HEAD"], work_dir)
            job.update(git=True, top=str(repo), work=str(work_dir), branch=branch, base=base.strip(), sub="server")
            return work_dir / "server"
        code, top = await sh(["git", "rev-parse", "--show-toplevel"], root, 15)
        if code == 0 and top.strip():
            top_p = Path(top.strip()).resolve()
            branch = f"buddy/{slug(job['task'])}-{job['id'][-5:]}"
            code, out = await sh(_git("worktree", "add", "-b", branch, str(work_dir), "HEAD"), top_p, 60)
            if code != 0:
                raise RuntimeError(f"couldn't make a git worktree: {out[-200:]}")
            code, base = await sh(["git", "rev-parse", "HEAD"], work_dir)
            sub = str(root.relative_to(top_p)) if root != top_p else ""
            job.update(git=True, top=str(top_p), work=str(work_dir), branch=branch, base=base.strip(), sub=sub)
            return work_dir / sub if sub else work_dir
        job.update(git=False, work=str(root), branch="", base="")
        return root

    async def _self_repo(self) -> Path:
        repo = self.data_dir / "self" / "alexa-buddy"
        if not (repo / ".git").is_dir():
            repo.parent.mkdir(parents=True, exist_ok=True)
            code, out = await sh(["git", "clone", "-q", SELF_REPO, str(repo)], repo.parent, 300)
            if code != 0:
                raise RuntimeError("couldn't download my own code from GitHub")
        code, out = await sh(["git", "fetch", "-q", "origin", "main"], repo, 120)
        if code != 0:
            raise RuntimeError("couldn't fetch my latest code from GitHub")
        await sh(["git", "worktree", "prune"], repo, 30)
        return repo

    async def _build(self, job: dict) -> None:
        root = await self._setup(job)
        self.save(job)
        self.log(job, "setup", text=(f"Working on branch {job['branch']} in a copy" if job["git"] else
                                     "Working in the folder itself; every file is backed up before it changes"))
        state = {"changed_lines": 0, "created": set(), "tests": None, "done": None}
        model_tier = "smart" if job["estimate"]["model"] == "sonnet" else "fast"
        plan = job.get("plan") or {}
        rules = self._rules(root, job["self"])
        system = BUILD_SYSTEM.format(turns=est_mod.SIZES.get(job["estimate"]["kind"], est_mod.SIZES["medium"])["turns"] + 4)
        if rules:
            system += "\n\nThe project's own rules:\n" + rules
        if job["self"]:
            system += ("\n\nThis project is Buddy itself (a FastAPI voice assistant). Run tests with: python3 -m pytest -q "
                       "tests/<file>.py. Some files are protected and can't be changed: " + ", ".join(PROTECTED[:12]) + ".")
        user = f"Task: {job['task']}"
        if plan.get("summary"):
            user += f"\n\nPlan: {plan['summary']}\nSteps:\n" + "\n".join(f"- {s}" for s in plan.get("steps") or [])
            if plan.get("files"):
                user += "\nFiles you'll probably change: " + ", ".join(plan["files"])
        messages = [{"role": "system", "content": system, "cache": True}, {"role": "user", "content": user}]
        t_end = time.monotonic() + MAX_SECONDS
        for turn in range(MAX_TURNS):
            if time.monotonic() > t_end:
                state["done"] = {"summary": "I ran out of time before finishing.", "tests_pass": False, "gave_up": True}
                break
            if job["spent_usd"] >= job["cap_usd"]:
                await self._pause_for_money(job)
                return
            res = await self.llm.chat(messages, tier=model_tier, tools=TOOLS, max_tokens=4000, effort="medium",
                                      kind="code", cache_tail=True)
            job["spent_usd"] += spend.cost_usd(res.model, res.usage)
            job["turns"] = turn + 1
            messages.append(res.assistant_message)
            if res.content:
                self.log(job, "think", text=res.content[:2000])
            if not res.tool_calls:
                state["done"] = {"summary": res.content[:400] or "Finished.", "tests_pass": bool(state["tests"])}
                break
            for call in res.tool_calls:
                name = call["function"]["name"]
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except ValueError:
                    args = {}
                result = await self._tool(job, root, name, args, state)
                messages.append({"role": "tool", "tool_call_id": call.get("id", name), "content": result})
            self.save(job)
            if state["done"]:
                break
        else:
            state["done"] = {"summary": "I used all my steps before finishing.", "tests_pass": False, "gave_up": True}
        await self._finish(job, root, state)

    async def _pause_for_money(self, job: dict) -> None:
        job["status"] = "over_budget"
        self.save(job)
        used = spend.say_money(job["spent_usd"]).replace("about ", "")
        self.log(job, "budget", text=f"Paused at ${job['spent_usd']:.4f}: the limit it said.")
        await self._say(f"I've used {used} on the coding job, which is the limit I said, and it isn't finished. "
                        f"Carry on for up to {spend.say_money(job['estimate']['usd_max'] * 0.5).replace('about ', '')} more?",
                        listen=True, pending={"intent": "code_more", "job": job["id"]})

    async def carry_on(self, job: dict) -> None:
        """A yes after the budget pause: half as much again, once."""
        if job.get("raised"):
            raise Refused("I've already had one extra go at this; it's better to plan it again")
        job["raised"] = True
        job["cap_usd"] = job["spent_usd"] + job["estimate"]["usd_max"] * 0.5
        job["status"] = "planned"
        self.save(job)
        # A fresh start on the same copy: the model sees what's changed so far through git diff and the files.
        job["task"] += " (carry on: some of it is done already; check git diff first)"
        self.start_build(job)

    # ---------- the tools ----------
    async def _tool(self, job: dict, root: Path, name: str, a: dict, state: dict) -> str:
        try:
            if name == "list_files":
                out = self._list(root, str(a.get("path") or "."))
            elif name == "search":
                out = self._search(root, str(a.get("pattern") or ""), str(a.get("path") or "."))
            elif name == "read_file":
                out = self._read(root, str(a.get("path") or ""), int(a.get("offset") or 1), int(a.get("limit") or READ_LIMIT))
            elif name == "edit_file":
                out = self._edit(job, root, str(a.get("path") or ""), str(a.get("old_text") or ""),
                                 str(a.get("new_text") or ""), state)
            elif name == "write_file":
                out = self._write(job, root, str(a.get("path") or ""), str(a.get("content") or ""), state)
            elif name == "run":
                out = await self._run(job, root, str(a.get("command") or ""), state)
            elif name == "todo":
                job["todo"] = [{"text": str(i.get("text", ""))[:160], "done": bool(i.get("done"))}
                               for i in (a.get("items") or [])[:20] if isinstance(i, dict)]
                self.log(job, "todo", items=job["todo"])
                out = "ok"
            elif name == "done":
                state["done"] = {"summary": str(a.get("summary") or "")[:500], "tests_pass": bool(a.get("tests_pass"))}
                out = "ok"
            else:
                out = f"error: there's no tool called {name}"
        except Refused as e:
            out = f"refused: {e}"
        except (OSError, ValueError) as e:
            out = f"error: {e}"
        if name not in ("todo", "done", "edit_file", "write_file", "run"):
            self.log(job, "look", tool=name, args={k: str(v)[:120] for k, v in a.items()}, text=out[:600])
        return out[:30_000]

    def _path(self, root: Path, rel: str) -> Path:
        if not rel:
            raise Refused("which file?")
        return _inside(rel, root)

    def _list(self, root: Path, rel: str) -> str:
        base = self._path(root, rel) if rel not in (".", "") else root
        lines: list[str] = []
        for p in sorted(base.iterdir()):
            if p.name.startswith(".") or p.name in SKIP_DIRS or SENSITIVE.search(p.name):
                continue
            if p.is_dir():
                kids = [c.name + ("/" if c.is_dir() else "") for c in sorted(p.iterdir())
                        if not c.name.startswith(".") and c.name not in SKIP_DIRS][:40]
                lines.append(f"{p.relative_to(root)}/  " + " ".join(kids))
            else:
                lines.append(f"{p.relative_to(root)}  ({p.stat().st_size} bytes)")
            if len(lines) >= 300:
                break
        return "\n".join(lines) or "(empty)"

    def _search(self, root: Path, pattern: str, rel: str) -> str:
        if not pattern:
            raise Refused("what should I look for?")
        try:
            rx = re.compile(pattern, re.I)
        except re.error:
            rx = re.compile(re.escape(pattern), re.I)
        base = self._path(root, rel) if rel not in (".", "") else root
        files = [base] if base.is_file() else est_mod._source_files(base)
        hits: list[str] = []
        for f in files:
            rel_f = str(f.relative_to(root))
            if SENSITIVE.search(rel_f):
                continue
            try:
                for i, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{rel_f}:{i}: {line.strip()[:200]}")
                        if len(hits) >= 80:
                            return "\n".join(hits) + "\n(more matches: narrow the search)"
            except OSError:
                continue
        return "\n".join(hits) or "no matches"

    def _read(self, root: Path, rel: str, offset: int, limit: int) -> str:
        p = self._path(root, rel)
        if not p.is_file():
            return f"{rel} isn't a file"
        if p.stat().st_size > 600_000:
            return f"{rel} is too big to read"
        lines = p.read_text(errors="replace").splitlines()
        start = max(1, offset)
        limit = max(1, min(limit, 600))
        chunk = lines[start - 1:start - 1 + limit]
        body = "\n".join(f"{n:>5}  {line}" for n, line in enumerate(chunk, start))
        more = f"\n(lines {start}-{start + len(chunk) - 1} of {len(lines)})" if len(lines) > len(chunk) else ""
        return (body or "(empty file)") + more

    def _guard_write(self, job: dict, root: Path, rel: str) -> Path:
        p = self._path(root, rel)
        rel_to_root = str(p.relative_to(root.resolve()))
        if job["self"] and is_protected(rel_to_root):
            raise Refused(f"{rel_to_root} is protected: it can't be changed by voice. Leave it and say so in done")
        if any(part in (".git",) for part in Path(rel_to_root).parts):
            raise Refused("git's own files are off limits")
        return p

    def _backup(self, job: dict, root: Path, p: Path) -> None:
        if job["git"] or not p.exists():
            return
        dest = self.dir / job["id"] / "backups" / p.relative_to(root.resolve())
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)

    def _edit(self, job: dict, root: Path, rel: str, old: str, new: str, state: dict) -> str:
        p = self._guard_write(job, root, rel)
        if not p.is_file():
            return f"{rel} doesn't exist (use write_file for a new file)"
        text = p.read_text(errors="replace")
        n = text.count(old) if old else 0
        if n != 1:
            return (f"old_text isn't in {rel}: read the file again and copy it exactly" if n == 0 else
                    f"old_text appears {n} times in {rel}: include more lines around it")
        after = text.replace(old, new, 1)
        diff = self._diff(rel, text, after)
        changed = sum(1 for line in diff.splitlines() if line[:1] in "+-" and line[:3] not in ("+++", "---"))
        if state["changed_lines"] + changed > MAX_CHANGED_LINES:
            raise Refused(f"that would take this job past {MAX_CHANGED_LINES} changed lines; finish with what you have")
        self._backup(job, root, p)
        p.write_text(after)
        state["changed_lines"] += changed
        self._changed(job, root, p)
        self.log(job, "edit", path=rel, diff=diff[:20_000])
        return "changed:\n" + diff[:4000]

    def _write(self, job: dict, root: Path, rel: str, content: str, state: dict) -> str:
        p = self._guard_write(job, root, rel)
        if p.exists() and str(p) not in state["created"]:
            return f"{rel} already exists: use edit_file to change it"
        if len(content) > 60_000:
            raise Refused("that file is too big for one go")
        lines = content.count("\n") + 1
        if state["changed_lines"] + lines > MAX_CHANGED_LINES:
            raise Refused(f"that would take this job past {MAX_CHANGED_LINES} changed lines")
        before = p.read_text(errors="replace") if p.exists() else ""
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        state["created"].add(str(p))
        state["changed_lines"] += lines
        if not job["git"]:
            job.setdefault("new_files", []).append(str(p))
        self._changed(job, root, p)
        diff = self._diff(rel, before, content)
        self.log(job, "edit", path=rel, diff=diff[:20_000], new=True)
        return f"wrote {rel} ({lines} lines)"

    def _changed(self, job: dict, root: Path, p: Path) -> None:
        rel = str(p.relative_to(root.resolve()))
        if rel not in job["changed"]:
            job["changed"].append(rel)

    @staticmethod
    def _diff(rel: str, a: str, b: str) -> str:
        return "".join(difflib.unified_diff(a.splitlines(True), b.splitlines(True), f"a/{rel}", f"b/{rel}", n=2))

    def _python(self, job: dict) -> str:
        return sys.executable if job["self"] else (shutil.which("python3") or "python3")

    async def _run(self, job: dict, root: Path, command: str, state: dict) -> str:
        try:
            argv = shlex.split(command)
        except ValueError:
            raise Refused("that command has unbalanced quotes") from None
        if not argv:
            raise Refused("which command?")
        timeout, is_test = RUN_S, False
        if argv[0] in ("python3", "python", "node") and len(argv) >= 2 and argv[1] != "-m":
            script = _inside(argv[1], root)
            if script.suffix not in ((".py",) if argv[0] != "node" else (".js", ".mjs", ".cjs")) or not script.is_file():
                raise Refused("I can only run a script file that's in the project")
            for x in argv[2:]:
                if not re.fullmatch(r"[\w.,:=+@%-]{1,80}", x) or ".." in x:
                    raise Refused(f"I won't pass {x} to the script")
            argv = [self._python(job) if argv[0] != "node" else (shutil.which("node") or "node"), str(script), *argv[2:]]
        else:
            if argv[0] == "python":
                argv[0] = "python3"
            if argv[0] == "git" and len(argv) > 1 and argv[1] in ("add", "commit"):
                raise Refused("I commit the work myself at the end; just change the files")
            argv = check_command(shlex.join(argv), root)
            is_test = argv[0] == "pytest" or argv[:3] == ["python3", "-m", "pytest"] or argv[0] == "npm"
            if argv[0] == "pytest":
                argv = [self._python(job), "-m", "pytest", *argv[1:]]
            elif argv[:3] == ["python3", "-m", "pytest"]:
                argv = [self._python(job), *argv[1:]]
            if is_test:
                timeout = SELF_TEST_S if job["self"] else TEST_S
                if argv[0] != "npm":
                    argv[3:3] = ["-p", "no:cacheprovider"]
        t0 = time.monotonic()
        code, out = await sh(argv, root, timeout)
        tail = out[-OUT_TAIL:]
        if is_test:
            state["tests"] = code == 0
            job["tests"] = {"ok": code == 0, "summary": _test_line(out), "command": command}
        self.log(job, "run", command=command, code=code, ms=int((time.monotonic() - t0) * 1000), text=tail[-4000:])
        return f"exit code {code}\n{tail}"

    # ---------- the end of a build ----------
    async def _finish(self, job: dict, root: Path, state: dict) -> None:
        done = state["done"] or {}
        job["summary"] = done.get("summary") or "Finished."
        if job["changed"] and state["tests"] is None and _has_tests(root):
            # It changed code but never ran the tests: run them now, so "keep it" is never offered blind.
            cmd = "python3 -m pytest -q -x" if (root / "tests").is_dir() or (root / "pytest.ini").is_file() else "npm test"
            try:
                await self._run(job, root, cmd, state)
            except Refused:
                pass
        if job["git"] and job["changed"]:
            work = Path(job["work"])
            await sh(_git("add", "-A"), work, 60)
            code, out = await sh(_git("commit", "-q", "-m", f"Buddy: {job['task'][:72]}", "-m", job["summary"][:500]), work, 60)
            _, stat = await sh(["git", "diff", "--stat", job["base"], "HEAD"], work, 30)
            job["diffstat"] = stat.strip()[-1500:]
            _, files = await sh(["git", "diff", "--name-only", job["base"], "HEAD"], work, 30)
            job["changed_top"] = [f for f in files.splitlines() if f.strip()]
            _, head = await sh(["git", "rev-parse", "HEAD"], work, 15)
            job["commit"] = head.strip()
        tests_ok = job["tests"]["ok"] if job.get("tests") else None
        if not job["changed"]:
            job["status"] = "failed" if done.get("gave_up") else "done"
        else:
            job["status"] = "built"
        est_mod.remember(self.data_dir, job["estimate"], job["spent_usd"], job["task"])
        self.save(job)
        cost = spend.say_money(job["spent_usd"]).replace("about ", "")
        guessed = spend.say_money(job["estimate"]["usd"]).replace("about ", "")
        self.log(job, "finish", text=job["summary"], tests=tests_ok, cost=round(job["spent_usd"], 5))
        if not job["changed"]:
            await self._say(f"I didn't change anything: {job['summary'].rstrip('.')}. It cost {cost}.")
            return
        n = len(job["changed"])
        tests = ("The tests pass. " if tests_ok else "The tests fail, so look at the code page before keeping it. "
                 if tests_ok is False else "There are no tests to run. ")
        ask = ("Want me to put it live? I'll restart, which takes about 20 seconds." if job["self"] else
               "Keep it?" if job["git"] else "Keep it, or undo it?")
        if job["self"] and not tests_ok:
            ask = "I won't put it live without passing tests; it's on the code page."
        await self._say(f"Done: {job['summary'].rstrip('.')}. I changed {n} file{'s' if n != 1 else ''}. {tests}"
                        f"It cost {cost} (I guessed {guessed}). {ask}", listen=not (job["self"] and not tests_ok),
                        pending={"intent": "code_keep", "job": job["id"]} if not (job["self"] and not tests_ok) else None)

    async def _say(self, text: str, listen: bool = False, pending: dict | None = None) -> None:
        if self.announce is not None:
            await self.announce(text, listen, pending)

    # ---------- 4. keep, undo ----------
    async def keep(self, job: dict) -> str:
        if job["status"] != "built":
            raise Refused("there's nothing waiting to be kept")
        if job["self"]:
            raise Refused("for my own code, say put it live")
        if not job["git"]:
            job["status"] = "kept"
            self.save(job)
            return "Kept. The old versions are still backed up if you say undo that."
        top, branch = Path(job["top"]), job["branch"]
        code, dirty = await sh(["git", "status", "--porcelain"], top, 30)
        mine = set(job.get("changed_top") or [])
        clash = [line[3:] for line in dirty.splitlines() if line[3:] in mine]
        if clash:
            raise Refused(f"you've got unsaved changes in {Path(clash[0]).name} too, so I've left it on the branch {branch}")
        code, out = await sh(["git", "merge", "--ff-only", "-q", branch], top, 60)
        if code != 0:
            raise Refused(f"your project has moved on since I started, so the change is waiting on the branch {branch}")
        await sh(["git", "worktree", "remove", "--force", job["work"]], top, 60)
        job["status"] = "kept"
        self.save(job)
        self.log(job, "kept", text=f"Merged {branch} into the project.")
        return "Kept: it's in your project now. Say undo that if you change your mind."

    async def undo(self, job: dict) -> str:
        st = job["status"]
        if st == "installed":
            return await self.uninstall(job)
        if st == "built" and job["git"]:
            await sh(["git", "worktree", "remove", "--force", job["work"]], Path(job["top"]), 60)
            job["status"] = "dropped"
            self.save(job)
            return f"Dropped. Nothing changed in your project (the work is still on the branch {job['branch']})."
        if st == "kept" and job["git"]:
            top = Path(job["top"])
            code, out = await sh(_git("revert", "--no-edit", job["commit"]), top, 60)
            if code != 0:
                raise Refused("I couldn't undo it cleanly; the project has changed since")
            job["status"] = "undone"
            self.save(job)
            return "Undone: I've added a change that takes it back out."
        if st in ("built", "kept") and not job["git"]:
            root = Path(job["root"]).resolve()
            backups = self.dir / job["id"] / "backups"
            restored = 0
            if backups.is_dir():
                for b in backups.rglob("*"):
                    if b.is_file():
                        dest = root / b.relative_to(backups)
                        shutil.copy2(b, dest)
                        restored += 1
            for f in job.get("new_files", []):
                p = Path(f)
                if p.exists():
                    t = trash_dir()
                    t.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(p), str(t / f"{p.name}.{job['id']}"))
            job["status"] = "undone"
            self.save(job)
            return f"Undone: {restored} file{'s' if restored != 1 else ''} put back, and new ones moved to the Trash."
        raise Refused("there's nothing of that job to undo")

    # ---------- 5. Buddy itself: put it live, with an automatic way back ----------
    def install_problem(self, job: dict, from_web: bool = False) -> str:
        if not job["self"]:
            return "that job wasn't on my own code"
        if job["status"] != "built":
            return "that change isn't ready to go live"
        if not (job.get("tests") or {}).get("ok"):
            return "its tests didn't pass"
        top = job.get("changed_top") or []
        prot = [f for f in top if is_protected(f[len("server/"):] if f.startswith("server/") else "../" + f)]
        if prot and not from_web:
            return f"it changes a protected file ({Path(prot[0]).name}), which needs your OK on the code page"
        if not (self.buddy_home / "server" / "buddy").is_dir():
            return "I'm not running from an installed copy of Buddy"
        if any(f.startswith("firmware/") for f in top):
            return "it touches the board's code, which needs you there to flash it"
        return ""

    async def install(self, job: dict, from_web: bool = False) -> str:
        why = self.install_problem(job, from_web)
        if why:
            raise Refused(why)
        work, home = Path(job["work"]), self.buddy_home
        before = self.dir / job["id"] / "before"
        new_files = []
        for rel in job["changed_top"]:
            src, dest = work / rel, home / rel
            if dest.exists():
                (before / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, before / rel)
            else:
                new_files.append(rel)
            if src.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
            elif dest.exists():
                shutil.move(str(dest), str(before / rel))      # it was deleted in the change: keep it in the backup
        job["new_files_live"] = new_files
        job["status"] = "installed"
        job["installed_at"] = time.time()
        self.save(job)
        self.log(job, "install", text="Copied into Buddy; restarting.", files=job["changed_top"])
        pending = {"job": job["id"], "at": time.time(), "home": str(home), "before": str(before), "new": new_files}
        (self.data_dir / "self").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "self" / "pending.json").write_text(json.dumps(pending))
        if not (Path.home() / "Library" / "LaunchAgents" / "com.buddy.server.plist").exists():
            return "It's copied in. Restart Buddy to use it (I can't restart myself when I wasn't started automatically)."
        self._watchdog(job, before, new_files)
        return "Putting it live now. I'll be back in about 20 seconds."

    def _watchdog(self, job: dict, before: Path, new_files: list[str]) -> None:
        """A tiny script that outlives Buddy's restart: if Buddy isn't healthy 60 s later, it puts the old files back
        and restarts it again. It runs on its own (a new session), so restarting Buddy doesn't stop it."""
        port = int(self.settings.get("port", 8000) or 8000)
        home = self.buddy_home
        marker = self.dir / job["id"] / "health"
        rm_new = " ".join(shlex.quote(str(home / f)) for f in new_files)
        script = f"""
sleep 4
launchctl kickstart -k gui/$(id -u)/com.buddy.server 2>/dev/null || true
for i in $(seq 1 12); do
  sleep 5
  if curl -sf -m 3 http://127.0.0.1:{port}/api/status >/dev/null; then echo ok > {shlex.quote(str(marker))}; exit 0; fi
done
cp -R {shlex.quote(str(before))}/. {shlex.quote(str(home))}/ 2>/dev/null
{f'mkdir -p ~/.Trash && mv {rm_new} ~/.Trash/ 2>/dev/null' if rm_new else ':'}
echo rolled_back > {shlex.quote(str(marker))}
launchctl kickstart -k gui/$(id -u)/com.buddy.server 2>/dev/null || true
"""
        if os.environ.get("BUDDY_NO_RESTART"):
            return                       # tests: never restart anything
        import subprocess
        subprocess.Popen(["/bin/bash", "-c", script], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_clean_env())

    async def uninstall(self, job: dict) -> str:
        before = self.dir / job["id"] / "before"
        home = self.buddy_home
        if before.is_dir():
            for b in before.rglob("*"):
                if b.is_file():
                    dest = home / b.relative_to(before)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(b, dest)
        t = trash_dir()
        for rel in job.get("new_files_live", []):
            p = home / rel
            if p.exists():
                t.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), str(t / f"{p.name}.{job['id']}"))
        job["status"] = "undone"
        self.save(job)
        self.log(job, "undo", text="Put the old files back; restarting.")
        self._watchdog(job, self.dir / job["id"] / "empty", [])
        return "Taking it back out. I'll restart, back in about 20 seconds."

    def after_restart(self) -> str:
        """At start-up: did a change just go live (or get rolled back)? Returns what to tell them, once."""
        pend = self.data_dir / "self" / "pending.json"
        try:
            p = json.loads(pend.read_text())
        except (OSError, ValueError):
            return ""
        job = self.jobs.get(p.get("job"))
        try:
            marker = (self.dir / p["job"] / "health").read_text().strip()
        except (OSError, KeyError):
            marker = ""
        if marker == "rolled_back" and job:
            job["status"] = "rolled_back"
            self.save(job)
            pend.unlink(missing_ok=True)
            return "That change of mine didn't start properly, so I put the old version back. Nothing's lost."
        if job and time.time() - p.get("at", 0) < 600:
            pend.unlink(missing_ok=True)
            return (f"I'm back, with the change live: {job['summary'].rstrip('.')}. It's only on this Mac until it's on "
                    "GitHub; say send it to GitHub if you want a pull request.")
        pend.unlink(missing_ok=True)
        return ""

    # ---------- 6. GitHub ----------
    async def push(self, job: dict) -> str:
        if not job["git"] or not job.get("commit"):
            raise Refused("that change isn't on a git branch")
        if self.github is None:
            raise Refused("GitHub isn't set up")
        top = Path(job["work"]) if Path(job["work"]).exists() else Path(job["top"])
        body = (f"{job['summary']}\n\nAsked for by voice: \"{job['task'][:300]}\"\n\nTests: "
                f"{'pass' if (job.get('tests') or {}).get('ok') else 'not passing or not run'}. "
                f"Cost: ${job['spent_usd']:.3f}.\n\nMade by Buddy's coder.")
        url = await self.github.open_pr(top, job["branch"], f"Buddy: {job['task'][:80]}", body)
        job["pr"] = url
        self.save(job)
        self.log(job, "pr", text=url)
        return url

    # ---------- what it says about itself ----------
    def status_text(self, job: dict | None = None) -> str:
        job = job or self.latest()
        if job is None:
            return "I haven't done any coding jobs yet."
        st = job["status"]
        spent = spend.say_money(job["spent_usd"]).replace("about ", "")
        todo = job.get("todo") or []
        doing = next((t["text"] for t in todo if not t["done"]), "")
        return {
            "estimated": f"I've priced {job['task'][:60]} at {self.price_words(job)}, waiting for your yes.",
            "planning": "I'm writing the plan.",
            "planned": f"The plan's ready, waiting for your yes to build it: {self.price_words(job)}.",
            "building": (f"I'm coding: {doing}. " if doing else "I'm coding. ") +
                        f"{sum(t['done'] for t in todo)} of {len(todo)} done, {spent} so far." if todo else
                        f"I'm coding, {spent} so far.",
            "over_budget": f"Paused at the price limit, {spent} spent; waiting for you.",
            "built": f"Finished: {job['summary'].rstrip('.')}. Waiting for you to keep it or not.",
            "kept": f"Done and kept: {job['summary'].rstrip('.')}.",
            "installed": f"Live: {job['summary'].rstrip('.')}.",
        }.get(st, f"The last coding job is {st.replace('_', ' ')}" + (f": {job.get('why')}" if job.get("why") else "") + ".")

    def public(self, job: dict) -> dict:
        return {k: v for k, v in job.items() if k not in ("root", "work", "top")} | {"where": Path(job["root"]).name}


def _test_line(out: str) -> str:
    for line in reversed(out.strip().splitlines()):
        if re.search(r"\b(passed|failed|error|no tests ran|tests?)\b", line, re.I):
            return line.strip(" =")[:160]
    return (out.strip().splitlines() or [""])[-1][:160]


def _has_tests(root: Path) -> bool:
    if (root / "tests").is_dir() or (root / "pytest.ini").is_file():
        return True
    try:
        return '"test"' in (root / "package.json").read_text()
    except OSError:
        return False
