"""Jobs with a watcher (0.9), and the shared record Buddy reads from (1.0).

A job is a goal with steps. Some steps are commands. A plain program (the watcher) runs them, times them, keeps
a heartbeat, trims what they print and tells Buddy when they finish. No Claude call happens while a command runs,
so waiting costs nothing. Steps marked `parallel` that sit next to each other run side by side.

Safety, in code, before anything runs:
  * only read-only programs from a short allowed list (ls, cat, wc, du, df, grep, find, head, tail, ...);
  * no shell, so no pipes, redirects, `;` or `&&` ever reach the Mac;
  * every path must be inside the allowed folder (~/BuddyTest to begin with);
  * `find` can't delete or run anything; each command has a time limit; output is cut to 4 KB;
  * caps: 40 steps and 10 minutes a job, 2 jobs at once.
Writing and deleting come later (the terminal step); this version can only look.

One piece of code (JobBoard) writes data/jobs/<id>/job.json, so there are never half-written states. log.jsonl is
append-only: every command and what came back. Buddy answers "what are you doing?" from this record, not from memory.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import shutil
import time
from pathlib import Path

log = logging.getLogger("buddy.jobs")

MAX_STEPS = 40
MAX_JOB_S = 600
THINK_LIMIT_S = 180       # a research/thinking step (the old background jobs) gets three minutes
MAX_JOBS_AT_ONCE = 2
MAX_PARALLEL = 3
COMMAND_S = 8
LONG_COMMAND_S = 60
OUTPUT_CAP = 4096
HEARTBEAT_S = 1.0
STUCK_AFTER_S = 60

# Allowed programs and the flags each may NOT have. Anything not listed is refused.
READ_ONLY = {"ls", "cat", "head", "tail", "wc", "du", "df", "grep", "find", "file", "stat", "date", "pwd", "uname",
             "sort", "uniq", "echo", "basename", "dirname", "tree"}
NO_PATHS = {"date", "pwd", "uname", "echo"}
FIND_BAD = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
# Programs that change files, inside the allowed folder only. mv and cp never overwrite (-n is added), and "trash"
# moves things to the Trash instead of deleting them, so nothing here is final.
WRITE_FLAGS = {"mkdir": {"-p"}, "touch": set(), "cp": {"-n", "-r", "-R", "-p"}, "mv": {"-n"}, "trash": set(),
               "write": set(), "append": set()}
WRITE_FLAGS["replace"] = set()
BUILTIN = {"write", "append", "trash", "replace"}      # done by Buddy itself, not by a program
# Real projects (1.5): tests and git, only after a spoken yes to the plan. Never push, reset, checkout or delete.
RUN_PROGS = {"git", "pytest", "python3", "npm"}
GIT_READ = {"status", "diff", "log", "show", "branch"}
GIT_WRITE = {"add", "commit"}
GIT_FLAGS = {"status": {"-s", "--short", "-b", "--branch"},
             "diff": {"--stat", "--staged", "--cached", "--name-only", "--name-status", "--shortstat"},
             "log": {"--oneline", "--stat", "--name-only"}, "show": {"--stat", "--oneline", "--name-only"},
             "branch": {"-a", "-v", "--show-current", "-vv"}, "add": {"-A", "--all"}, "commit": {"-m"}}
PYTEST_FLAGS = {"-q", "-x", "-v", "-vv", "--tb=short", "--tb=line", "--tb=no", "--maxfail=1", "-rf"}
RUN_COMMAND_S = 180
SENSITIVE = re.compile(r"(^|/)(\.env[^/]*|\.ssh|\.aws|\.gnupg|id_(rsa|ed25519|ecdsa)[^/]*|[^/]*\.pem|[^/]*\.key|"
                       r"secrets?\.json|credentials[^/]*|\.netrc|\.npmrc|\.pypirc)(/|$)", re.I)
MAX_TEXT = 4096
MAX_SUB = 6
ACTIVE = {"planning", "waiting_for_yes", "running", "paused", "stuck", "checking"}
FINAL = {"done", "failed", "stopped"}
ALLOWED = {  # state machine: from -> to
    "planning": {"waiting_for_yes", "running", "stopped"},
    "waiting_for_yes": {"running", "stopped"},
    "running": {"paused", "stuck", "checking", "done", "failed", "stopped"},
    "paused": {"running", "stopped"},
    "stuck": {"running", "failed", "stopped"},
    "checking": {"done", "failed", "stopped"},
    "done": set(), "failed": set(), "stopped": set(),
}


class Refused(Exception):
    """A command that isn't allowed, with the reason in words they can hear."""


def default_root() -> Path:
    return Path(os.environ.get("BUDDY_JOBS_ROOT") or Path.home() / "BuddyTest")


def check_command(command: str, root: Path) -> list[str]:
    """The command split into words, or Refused. Nothing here runs anything."""
    try:
        argv = shlex.split(command)
    except ValueError:
        raise Refused("that command has unbalanced quotes") from None
    if not argv:
        raise Refused("that step has no command")
    prog = argv[0]
    if prog not in READ_ONLY and prog not in WRITE_FLAGS and prog not in RUN_PROGS:
        raise Refused(f"{prog} isn't one of the commands I'm allowed to run")
    if any(c in command for c in "|;&><`$\n"):
        raise Refused("pipes, redirects and chaining aren't allowed")
    if prog in RUN_PROGS:
        return _check_run(argv, root)
    if prog in WRITE_FLAGS:
        return _check_write(argv, root)
    if prog == "find" and FIND_BAD & set(argv):
        raise Refused("find can't delete or run things")
    if prog == "sort" and any(a in ("-o", "--output") or a.startswith("--output=") for a in argv):
        raise Refused("sort can't write files")
    root = root.resolve()
    pattern_next = prog == "grep"
    for a in argv[1:]:
        if a.startswith("-") and a != "-":
            continue
        if prog in NO_PATHS:
            continue
        if pattern_next:        # grep's first plain word is what to look for, not a place
            pattern_next = False
            continue
        if prog == "find" and a in ("(", ")", "!"):
            continue
        p = (root / os.path.expanduser(a)).resolve() if not os.path.isabs(os.path.expanduser(a)) \
            else Path(os.path.expanduser(a)).resolve()
        if root != p and root not in p.parents:
            raise Refused(f"{a} is outside the folder I'm allowed to look in")
        if SENSITIVE.search(str(p.relative_to(root)) if p != root else ""):
            raise Refused(f"{a} looks like a secret (keys, passwords), so I won't open it")
    return argv


def _inside(a: str, root: Path) -> Path:
    root = root.resolve()
    expanded = os.path.expanduser(a)
    p = (Path(expanded) if os.path.isabs(expanded) else root / expanded).resolve()
    if root != p and root not in p.parents:
        raise Refused(f"{a} is outside the folder I'm allowed to work in")
    if p != root and SENSITIVE.search(str(p.relative_to(root))):
        raise Refused(f"{a} looks like a secret (keys, passwords), so I won't touch it")
    return p


def _check_write(argv: list[str], root: Path) -> list[str]:
    prog, rest = argv[0], argv[1:]
    flags = [a for a in rest if a.startswith("-") and a != "-"]
    args = [a for a in rest if a not in flags]
    bad = [f for f in flags if f not in WRITE_FLAGS[prog]]
    if bad and prog not in ("write", "append", "replace"):
        raise Refused(f"{prog} {bad[0]} isn't allowed")
    if prog == "replace":
        if len(rest) != 3 or not rest[1]:
            raise Refused("replace needs a file, the exact old text, and the new text")
        _inside(rest[0], root)
        if len(rest[1]) + len(rest[2]) > MAX_TEXT:
            raise Refused("that's too much text for one step")
        return argv
    if prog in ("write", "append"):
        if len(rest) < 2:
            raise Refused(f"{prog} needs a file name and the text")
        _inside(rest[0], root)
        if len(" ".join(rest[1:])) > MAX_TEXT:
            raise Refused("that's too much text for one step")
        return argv
    if not args:
        raise Refused(f"{prog} needs something to work on")
    if prog in ("cp", "mv") and len(args) < 2:
        raise Refused(f"{prog} needs a source and a place to put it")
    for a in args:
        p = _inside(a, root)
        if prog == "trash" and p == root.resolve():
            raise Refused("I won't trash the whole folder")
    return argv


_REF = re.compile(r"^[A-Za-z0-9_./~^@-]+$")


def _check_run(argv: list[str], root: Path) -> list[str]:
    """git (looking, add, commit), pytest and npm test: the tools for working on a real project."""
    prog = argv[0]
    if prog == "git":
        sub = argv[1] if len(argv) > 1 else ""
        if sub not in GIT_READ | GIT_WRITE:
            raise Refused(f"git {sub or '(nothing)'} isn't allowed; I can look, add and commit, never push or rewrite")
        rest, i = argv[2:], 0
        out = ["git", sub]
        while i < len(rest):
            a = rest[i]
            if a.startswith("-"):
                if re.fullmatch(r"-\d{1,3}", a) and sub == "log":
                    out.append(a)
                elif a == "-n" and sub == "log" and i + 1 < len(rest) and rest[i + 1].isdigit():
                    out += [a, rest[i + 1]]; i += 1
                elif a == "-m" and sub == "commit" and i + 1 < len(rest) and rest[i + 1].strip():
                    out += [a, rest[i + 1][:300]]; i += 1
                elif a in GIT_FLAGS[sub]:
                    out.append(a)
                else:
                    raise Refused(f"git {sub} {a} isn't allowed")
            elif sub == "commit":
                raise Refused("git commit needs a message: -m \"what changed\"")
            elif sub == "add" or a == ".":
                _inside(a, root)
                out.append(a)
            elif _REF.match(a) and ".." not in a.replace("...", "").replace("..", "") or re.fullmatch(r"[\w~^@-]+\.\.\.?[\w~^@-]+", a):
                out.append(a)
            else:
                raise Refused(f"I don't understand {a} in a git command")
            i += 1
        if sub == "commit" and "-m" not in out:
            raise Refused("git commit needs a message: -m \"what changed\"")
        if sub == "add" and len(out) == 2:
            raise Refused("git add needs something to add")
        return out
    if prog == "npm":
        if argv[1:] in (["test"], ["run", "test"]):
            return argv
        raise Refused("npm: I can only run the tests (npm test)")
    rest = argv[1:] if prog == "pytest" else argv[3:] if argv[:3] == ["python3", "-m", "pytest"] else None
    if rest is None:
        raise Refused("python3: I can only run the tests (python3 -m pytest)")
    out, i = argv[:1] if prog == "pytest" else argv[:3], 0
    while i < len(rest):
        a = rest[i]
        if a in PYTEST_FLAGS:
            out.append(a)
        elif a == "-k" and i + 1 < len(rest) and re.fullmatch(r"[\w .()-]{1,80}", rest[i + 1]):
            out += [a, rest[i + 1]]; i += 1
        elif a.startswith("-"):
            raise Refused(f"pytest {a} isn't allowed")
        else:
            _inside(a.split("::")[0], root)
            out.append(a)
        i += 1
    return out


def is_write(command: str) -> bool:
    """Anything that changes files or runs a project's code: planned first, and only after a yes."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if not argv:
        return False
    if argv[0] == "git":
        return len(argv) > 1 and argv[1] not in GIT_READ
    return argv[0] in WRITE_FLAGS or argv[0] in RUN_PROGS


def trash_dir() -> Path:
    return Path(os.environ.get("BUDDY_TRASH") or Path.home() / ".Trash")


def run_builtin(argv: list[str], root: Path, backup_dir: Path | None = None) -> tuple[int, str]:
    """write, append, trash: done in-process, inside the allowed folder, never overwriting."""
    prog = argv[0]
    root = root.resolve()
    try:
        if prog in ("write", "append"):
            target = _inside(argv[1], root)
            text = " ".join(argv[2:]) + "\n"
            if prog == "write" and target.exists():
                return 1, f"{argv[1]} already exists (use append to add to it)"
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "a") as f:
                f.write(text)
            return 0, f"{'wrote' if prog == 'write' else 'added to'} {argv[1]}"
        if prog == "replace":
            target = _inside(argv[1], root)
            if not target.is_file() or target.stat().st_size > 400_000:
                return 1, f"{argv[1]} isn't a normal-sized text file"
            text = target.read_text()
            n = text.count(argv[2])
            if n != 1:
                return 1, (f"that text isn't in {argv[1]}" if n == 0 else f"that text appears {n} times in {argv[1]}, "
                           "so I'm not sure which to change")
            if backup_dir is not None:
                backup_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup_dir / f"{target.name}.{time.strftime('%H%M%S')}.bak")
            target.write_text(text.replace(argv[2], argv[3], 1))
            return 0, f"changed {argv[1]}" + (" (a backup is kept)" if backup_dir is not None else "")
        moved = []
        dest_dir = trash_dir()
        dest_dir.mkdir(parents=True, exist_ok=True)
        for a in argv[1:]:
            src = _inside(a, root)
            if not src.exists():
                return 1, f"{a} isn't there"
            dest = dest_dir / src.name
            n = 1
            while dest.exists():
                dest = dest_dir / f"{src.stem} {n}{src.suffix}"
                n += 1
            shutil.move(str(src), str(dest))
            moved.append(a)
        return 0, "moved to the Trash: " + ", ".join(moved)
    except Refused as e:
        return 1, str(e)
    except OSError as e:
        return 1, f"couldn't do it: {e}"


def _trim(b: bytes) -> str:
    text = b.decode("utf-8", "replace")
    return text if len(text) <= OUTPUT_CAP else text[:OUTPUT_CAP] + "\n...(cut)"


class JobBoard:
    def __init__(self, data_dir, root: Path | None = None, announce=None):
        self.dir = Path(data_dir) / "jobs"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.root = Path(root) if root else default_root()
        self.announce = announce            # async (text, listen) -> None, set by the brain (goes through hub.announce)
        self.thinker = None                 # async (task, words) -> text: research and writing steps (the old background jobs)
        self.runner = None                  # async (step, root) -> text: reviews with a chosen model (projects.run_model_step)
        self.tasks: dict[str, asyncio.Task] = {}
        self.jobs: dict[str, dict] = {}
        self._load()

    # ---------- storage (only this class writes job.json) ----------
    def _load(self) -> None:
        for f in sorted(self.dir.glob("*/job.json")):
            try:
                self.jobs[f.parent.name] = json.loads(f.read_text())
            except (OSError, ValueError):
                log.warning("couldn't read %s", f)

    def _save(self, job: dict) -> None:
        d = self.dir / job["id"]
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "job.json.tmp"
        tmp.write_text(json.dumps(job, indent=1))
        tmp.replace(d / "job.json")

    def log(self, job: dict, **entry) -> None:
        entry["t"] = round(time.time(), 1)
        try:
            with open(self.dir / job["id"] / "log.jsonl", "a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError as e:
            log.warning("job log: %s", e)

    def recover(self) -> list[dict]:
        """After a restart: anything that was running was cut off. Paused, so Buddy can offer to carry on."""
        out = []
        for job in self.jobs.values():
            if job["status"] in ("running", "checking", "stuck", "planning"):
                job["status"] = "paused"
                job["note"] = "interrupted by a restart"
                for s in job["steps"]:
                    if s["status"] == "doing":
                        s["status"] = "todo"
                self.log(job, event="recovered")
                self._save(job)
                out.append(job)
        return out

    # ---------- creating and changing ----------
    def active(self) -> list[dict]:
        return [j for j in self.jobs.values() if j["status"] in ACTIVE]

    def _root(self, job: dict) -> Path:
        return Path(job.get("root") or self.root)

    def create(self, goal: str, steps: list[dict], plan_first: bool = False, ask: str = "",
               root: Path | None = None, project: str = "") -> dict:
        root = Path(root) if root else self.root
        if not root.is_dir() and root != self.root:
            raise Refused("that project folder isn't there any more")
        if len(steps) > MAX_STEPS:
            raise Refused(f"that's {len(steps)} steps and the limit is {MAX_STEPS}")
        if not steps:
            raise Refused("a job needs at least one step")
        running = [j for j in self.active() if j["status"] in ("running", "waiting_for_yes")]
        if len(running) >= MAX_JOBS_AT_ONCE:
            raise Refused("I've already got two jobs on the go")
        clean = []
        for s in steps:
            clean.append(self._clean_step(s, root))
        risky = any(is_write(s["command"]) for s in clean)
        if risky or len(clean) > 5:
            plan_first = True          # anything that changes files, or a long job, is planned and agreed first
        root.mkdir(parents=True, exist_ok=True)
        job = {"root": str(root), "project": project, "id": time.strftime("%Y%m%d-%H%M%S") + f"-{len(self.jobs) % 100:02d}", "goal": goal.strip()[:300],
               "status": "planning", "steps": clean, "notes": [], "created": time.time(), "heartbeat": time.time(),
               "budget": {"steps": MAX_STEPS, "seconds": MAX_JOB_S, "used_s": 0.0}, "note": "", "writes": risky,
               "ask": ask.strip()[:200]}
        self.jobs[job["id"]] = job
        self._set(job, "waiting_for_yes" if plan_first else "running")
        self.log(job, event="created", goal=job["goal"], steps=len(clean))
        return job

    def _clean_step(self, s: dict, root: Path) -> dict:
        text = str(s.get("text") or s.get("command") or "step").strip()[:200]
        cmd = str(s.get("command") or "").strip()
        if cmd:
            check_command(cmd, root)   # refused here, at planning time, not half way through
        think = str(s.get("think") or "").strip()[:4000]
        attach = [str(x)[:200] for x in (s.get("attach") or [])][:60]
        model = str(s.get("model") or "")[:12]
        verify = str(s.get("verify") or "").strip()
        if verify:
            check_command(verify, root)
            if is_write(verify):
                raise Refused("a check can only look, not change anything")
        sub = [str(x).strip()[:80] for x in (s.get("sub") or []) if str(x).strip()][:MAX_SUB]
        return {"text": text, "command": cmd, "parallel": bool(s.get("parallel")), "long": bool(s.get("long")),
                "think": think, "words": int(s.get("words") or 110), "attach": attach, "model": model,
                "verify": verify, "expect": str(s.get("expect") or "")[:80], "sub": sub, "checked": None,
                "status": "todo", "output": "", "exit": None, "seconds": None}

    def _set(self, job: dict, status: str) -> None:
        if status != job["status"] and status not in ALLOWED[job["status"]]:
            self.log(job, event="refused_transition", frm=job["status"], to=status)
            raise Refused(f"that job is {job['status']}, so it can't go to {status}")
        job["status"] = status
        job["heartbeat"] = time.time()
        self._save(job)

    def edit(self, job_id: str, op: str, n: int = 0, text: str = "", command: str = "", goal: str = "") -> str:
        job = self.jobs[job_id]
        if job["status"] in FINAL:
            raise Refused("that job has finished")
        steps = job["steps"]
        i = n - 1
        if op == "goal":
            job["goal"] = goal.strip()[:300]
        elif op == "skip":
            if not 0 <= i < len(steps) or steps[i]["status"] != "todo":
                raise Refused("I can only skip a step that hasn't started")
            steps[i]["status"] = "skipped"
        elif op == "remove":
            if not 0 <= i < len(steps) or steps[i]["status"] != "todo":
                raise Refused("I can only remove a step that hasn't started")
            steps.pop(i)
        elif op == "add":
            if len(steps) >= MAX_STEPS:
                raise Refused("that's the most steps a job can have")
            new = self._clean_step({"text": text, "command": command}, self._root(job))
            at = min(max(i, 0), len(steps)) if n else len(steps)
            if at < len(steps) and steps[at]["status"] != "todo":
                at = max(at, max((k for k, s in enumerate(steps) if s["status"] != "todo"), default=-1) + 1)
            steps.insert(at, new)
        else:
            raise Refused(f"I don't know how to {op} a job")
        self.log(job, event="edit", op=op, n=n, text=text, command=command)
        self._save(job)
        return self.plan_text(job)

    def pause(self, job_id: str) -> None:
        self._set(self.jobs[job_id], "paused")

    def resume(self, job_id: str) -> None:
        job = self.jobs[job_id]
        self._set(job, "running")
        self.start(job_id)

    def stop(self, job_id: str) -> None:
        job = self.jobs[job_id]
        self._set(job, "stopped")
        t = self.tasks.get(job_id)
        if t:
            t.cancel()

    def go(self, job_id: str) -> None:
        """Yes to the plan, or carry on after a pause."""
        job = self.jobs[job_id]
        if job["status"] != "running":
            self._set(job, "running")
        self.start(job_id)

    # ---------- running ----------
    def start(self, job_id: str) -> None:
        t = self.tasks.get(job_id)
        if t and not t.done():
            return
        self.tasks[job_id] = asyncio.get_running_loop().create_task(self._run(job_id))

    async def _say(self, text: str, listen: bool = False) -> None:
        if self.announce:
            try:
                await (self.announce(text, listen) if listen else self.announce(text))
            except Exception:  # noqa: BLE001 - a failed announcement must not kill a job
                log.exception("couldn't announce a job result")

    async def _run(self, job_id: str) -> None:
        job = self.jobs[job_id]
        t0 = time.monotonic() - job["budget"].get("used_s", 0.0)
        try:
            while job["status"] == "running":
                job["heartbeat"] = time.time()
                if time.monotonic() - t0 > MAX_JOB_S:
                    self.log(job, event="time_cap")
                    job["note"] = "ran out of time"
                    self._set(job, "failed")
                    await self._say(f"I stopped {job['goal']}: it ran past ten minutes.")
                    return
                batch = self._next_batch(job)
                if not batch:
                    break
                await asyncio.gather(*(self._do(job, s) for s in batch))
                job["budget"]["used_s"] = round(time.monotonic() - t0, 1)
                self._save(job)
                if job["status"] != "running":
                    return          # paused or stopped between steps: edits and steering land here
                bad = [s for s in batch if s["status"] == "failed"]
                if bad and bad[0].get("think"):
                    job["note"] = "couldn't finish the thinking"
                    self._set(job, "failed")
                    await self._say(f"Sorry, I couldn't finish {job['goal']}. Ask me again?")
                    return
                if bad:
                    job["note"] = f"step failed: {bad[0]['text']}"
                    self._set(job, "stuck")
                    await self._say(f"I got stuck on {job['goal']}. {bad[0]['text']} didn't work: "
                                    f"{_first_line(bad[0]['output']) or 'no reason given'}.")
                    return
            if job["status"] == "running":
                self._set(job, "checking")
                ok, why = self.check(job)
                self._set(job, "done" if ok else "failed")
                self.log(job, event="finished", ok=ok, why=why)
                await self._say(self.finish_text(job, ok, why), listen=bool(ok and job.get("ask") and self._thinking(job)))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the watcher itself failed: say so, never go quiet
            log.exception("job watcher failed")
            if job["status"] in ACTIVE:
                job["status"] = "failed"
                job["note"] = "the watcher failed"
                self._save(job)
            await self._say(f"Sorry, {job['goal']} went wrong inside me.")

    def _next_batch(self, job: dict) -> list[dict]:
        todo = [s for s in job["steps"] if s["status"] == "todo"]
        if not todo:
            return []
        first = todo[0]
        if not first["parallel"]:
            return [first]
        batch = []
        for s in job["steps"]:
            if s["status"] != "todo":
                continue
            if not s["parallel"] or len(batch) >= MAX_PARALLEL:
                break
            batch.append(s)
        return batch

    async def _do(self, job: dict, step: dict) -> None:
        step["status"] = "doing"
        self._save(job)
        if step.get("think"):            # research or writing: the old background jobs, now on the same board
            began = time.monotonic()
            try:
                if not (step.get("model") and self.runner is not None) and self.thinker is None:
                    raise RuntimeError("nothing to think with")
                if step.get("model") and self.runner is not None:      # a review: the chosen model reads the project's files
                    text = await asyncio.wait_for(self.runner(step, self._root(job)), timeout=THINK_LIMIT_S)
                else:
                    text = await asyncio.wait_for(self.thinker(step["think"], step.get("words", 110)), timeout=THINK_LIMIT_S)
                step.update(status="done" if text else "failed", output=text or "no answer", exit=0 if text else 1)
            except asyncio.CancelledError:
                step["status"] = "todo"
                raise
            except Exception as e:  # noqa: BLE001 - one failed thought must not break the board
                log.warning("thinking step failed: %s", e)
                step.update(status="failed", output=str(e)[:200] or "it didn't work", exit=1)
            step["seconds"] = round(time.monotonic() - began, 2)
            self.log(job, event="think", step=step["text"], ok=step["status"] == "done", output=step["output"][:500])
            return
        if not step["command"]:          # a note-to-self step: nothing to run
            step["status"] = "done"
            return
        began = time.monotonic()
        limit = LONG_COMMAND_S if step["long"] else COMMAND_S
        try:
            root = self._root(job)
            argv = check_command(step["command"], root)   # checked again: an edit may have changed it
            if argv[0] in RUN_PROGS:
                limit = RUN_COMMAND_S
            if argv[0] in BUILTIN:
                code, out = run_builtin(argv, root, self.dir / job["id"] / "backups")
                step.update(exit=code, output=out, status="done" if code == 0 else "failed")
                await self._verify(job, step)
                step["seconds"] = round(time.monotonic() - began, 2)
                self.log(job, event="step", step=step["text"], command=step["command"], exit=code,
                         seconds=step["seconds"], output=out[:1000])
                return
            if argv[0] in ("cp", "mv") and "-n" not in argv:
                argv.insert(1, "-n")                           # never overwrite a file that's already there
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=str(root), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.DEVNULL, env=_clean_env())
        except Refused as e:
            step.update(status="failed", output=str(e), exit=None)
            self.log(job, event="refused", step=step["text"], why=str(e))
            return
        except OSError as e:
            step.update(status="failed", output=f"couldn't start it: {e}", exit=None)
            return
        beat = asyncio.create_task(self._heartbeat(job))
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=limit)
            step["exit"] = proc.returncode
            step["output"] = _trim(out)
            step["status"] = "done" if proc.returncode == 0 else "failed"
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            step.update(status="failed", output=f"it took longer than {limit} seconds", exit=None)
        except asyncio.CancelledError:
            proc.kill()
            step["status"] = "todo"        # cut off: it will be run again if the job is resumed
            raise
        finally:
            beat.cancel()
        await self._verify(job, step)
        step["seconds"] = round(time.monotonic() - began, 2)
        self.log(job, event="step", step=step["text"], command=step["command"], exit=step["exit"],
                 seconds=step["seconds"], output=step["output"][:1000])

    async def _verify(self, job: dict, step: dict) -> None:
        """A step is done only when its check passes: a look-only command that must succeed (and may have to print
        something). A step with no check counts as done when its own command worked."""
        if step["status"] != "done" or not step.get("verify"):
            return
        try:
            argv = check_command(step["verify"], self._root(job))
            proc = await asyncio.create_subprocess_exec(*argv, cwd=str(self._root(job)), env=_clean_env(), stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=COMMAND_S)
            text = _trim(out)
            ok = proc.returncode == 0 and (not step.get("expect") or step["expect"] in text)
        except (Refused, OSError, asyncio.TimeoutError) as e:
            ok, text = False, str(e) or "the check didn't finish"
        step["checked"] = ok
        self.log(job, event="verify", step=step["text"], ok=ok, output=text[:500])
        if not ok:
            step.update(status="failed", output=f"it ran, but the check failed: {_first_line(text) or 'no match'}")

    async def _heartbeat(self, job: dict) -> None:
        while True:
            job["heartbeat"] = time.time()
            await asyncio.sleep(HEARTBEAT_S)

    def stuck_jobs(self, now: float | None = None) -> list[dict]:
        """Running jobs with no heartbeat for a minute (the watchdog; the hub calls this now and then)."""
        now = now or time.time()
        return [j for j in self.jobs.values() if j["status"] == "running" and now - j["heartbeat"] > STUCK_AFTER_S]

    def mark_stuck(self, job: dict) -> None:
        job["note"] = "no sign of life for a minute"
        self._set(job, "stuck")

    # ---------- checking ----------
    def check(self, job: dict) -> tuple[bool, str]:
        """Done means every step that wasn't skipped is done. A step that failed never counts as done."""
        steps = [s for s in job["steps"] if s["status"] != "skipped"]
        done = [s for s in steps if s["status"] == "done"]
        if steps and len(done) == len(steps):
            return True, f"{len(done)} step{'s' if len(done) != 1 else ''} done"
        return False, f"{len(steps) - len(done)} step(s) not done"

    # ---------- words (Buddy answers from these, not from memory) ----------
    def _thinking(self, job: dict) -> bool:
        return any(s.get("think") for s in job["steps"])

    def finish_text(self, job: dict, ok: bool, why: str) -> str:
        if not ok:
            return f"I couldn't finish {job['goal']}: {why}."
        if self._thinking(job):            # research and writing: the answer itself, as the old background jobs said it
            said = next((s["output"] for s in job["steps"] if s.get("think") and s["output"]), "")
            return f"I've done {job['goal']}. {said}" + (f" {job['ask']}" if job.get("ask") else "")
        last = next((s for s in reversed(job["steps"]) if s["status"] == "done" and s["output"].strip()), None)
        result = _first_line(last["output"], 160) if last else ""
        checked = sum(1 for s in job["steps"] if s.get("checked"))
        extra = f", {checked} with their own check" if checked else ""
        return f"Done: {job['goal']}. " + (f"{result}. " if result else "") + f"Checked: {why}{extra}."

    def plan_text(self, job: dict) -> str:
        names = {"todo": "to do", "doing": "doing now", "done": "done", "failed": "failed", "skipped": "skipped"}
        parts = [f"{i}. {s['text']} ({names[s['status']]})" for i, s in enumerate(job["steps"], 1)]
        return f"{job['goal']}: " + "; ".join(parts)

    def details(self, job: dict, n: int) -> str:
        if not 1 <= n <= len(job["steps"]):
            return "There's no step with that number."
        st = job["steps"][n - 1]
        if not st["sub"]:
            return f"Step {n}, {st['text']}, is a single action."
        return f"Step {n}, {st['text']}: " + "; ".join(f"{i}. {x}" for i, x in enumerate(st["sub"], 1)) + "."

    def dry_run_text(self, job: dict) -> str:
        steps = job["steps"]
        changes = sum(1 for s in steps if is_write(s["command"]))
        risk = (f"{changes} of them change files, none can delete for good" if changes else "none of them change anything")
        runs = any(s["command"].split()[:1] in (["pytest"], ["python3"], ["npm"]) for s in steps if s["command"])
        where = f" in {job['project']}" if job.get("project") else ""
        extra = " Running the tests runs that project's own code." if runs else ""
        return f"{len(steps)} steps{where}, {risk}.{extra} {self.plan_text(job)} Want me to go?"

    def status_text(self, job: dict | None = None) -> str:
        job = job or self.latest()
        if job is None:
            return "I'm not doing any jobs."
        steps = [s for s in job["steps"] if s["status"] != "skipped"]
        done = sum(1 for s in steps if s["status"] == "done")
        doing = next((s for s in steps if s["status"] == "doing"), None)
        head = f"{job['goal']}: {job['status'].replace('_', ' ')}."
        if job["status"] == "running":
            now = doing or next((s for s in steps if s["status"] == "todo"), None)
            return f"{head} Step {min(done + 1, len(steps))} of {len(steps)}: {now['text'] if now else 'finishing up'}."
        if job["status"] in ("stuck", "failed", "paused", "stopped") and job.get("note"):
            return f"{head} {job['note'].capitalize()}. {done} of {len(steps)} steps done."
        if job["status"] == "waiting_for_yes":
            return f"{head} {len(steps)} steps planned, nothing run yet."
        return f"{head} {done} of {len(steps)} steps done."

    def latest(self) -> dict | None:
        if not self.jobs:
            return None
        act = self.active()
        pool = act or list(self.jobs.values())
        return max(pool, key=lambda j: j["created"])

    def why(self, job: dict, n: int) -> str:
        """What a step did, from the log."""
        if not 1 <= n <= len(job["steps"]):
            return "There's no step with that number."
        s = job["steps"][n - 1]
        if not s["command"]:
            return f"Step {n} is just a note: {s['text']}."
        if s["status"] == "todo":
            return f"Step {n} hasn't run yet. It will run {s['command']} to {s['text'].lower()}."
        return (f"Step {n} ran {s['command']} to {s['text'].lower()}. "
                f"{'It worked' if s['status'] == 'done' else 'It failed'}"
                + (f" and printed: {_first_line(s['output'], 120)}" if s["output"].strip() else ".") )

    def context_block(self, now: float | None = None) -> str:
        """About 150 tokens for the prompt while a job exists (or finished in the last ten minutes); nothing otherwise."""
        now = now or time.time()
        live = [j for j in self.jobs.values()
                if j["status"] in ACTIVE or now - j.get("heartbeat", 0) < 600 and j["status"] in FINAL]
        if not live:
            return ""
        lines = ["Your jobs right now (this record is the truth; answer from it, never from memory):"]
        for j in live[-2:]:
            lines.append("- " + self.status_text(j) + " " + self.plan_text(j)[len(j["goal"]) + 2:][:400])
            if j.get("project"):
                lines.append(f"  (in the project {j['project']})")
        return "\n".join(lines)


def _clean_env() -> dict:
    """Programs started for a job get only what they need: none of Buddy's own settings or keys."""
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "SHELL")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_PAGER="cat", PAGER="cat", GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
    return env


def _first_line(text: str, n: int = 100) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:n]
    return ""
