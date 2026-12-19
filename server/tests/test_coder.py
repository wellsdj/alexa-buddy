"""Plans B, C and D (Buddy 2): the coder. The price first and nothing spent before a yes; a Claude Code style loop that
works on a copy; keep, undo, put live with an automatic way back; GitHub and your files. No test touches the internet:
the model is a script, git works on folders made here, and GitHub is a fake."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from buddy import coder as coder_mod
from buddy import projects as pj
from buddy.brain import Conversation
from buddy.coder import CodeBoard, is_protected
from buddy.github import GitHub, GitHubError, news_text
from buddy.homefiles import HomeFiles, NotAllowed
from buddy.jobboard import Refused
from buddy.llm import ChatResult
from tests.test_claude import make_brain


def run(c):
    return asyncio.run(c)


class Script:
    """A pretend model: hands back scripted turns, and counts every call (so we can prove none happen before a yes)."""
    def __init__(self, turns=(), usage=None):
        self.turns = list(turns)
        self.calls = []
        self.usage = usage or {"input_tokens": 1500, "output_tokens": 200}

    async def chat(self, messages, **kw):
        self.calls.append({"kind": kw.get("kind"), "tools": bool(kw.get("tools")), "n": len(messages)})
        t = self.turns.pop(0) if self.turns else {"tools": [("done", {"summary": "Nothing more to do."})]}
        calls = [{"id": f"c{len(self.calls)}-{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
                 for i, (n, a) in enumerate(t.get("tools", []))]
        return ChatResult(content=t.get("content", ""), tool_calls=calls, model="claude-haiku-5-5",
                          usage=t.get("usage", self.usage))


PLAN = {"content": json.dumps({"summary": "Fix add() in calc.py so it adds.", "steps": ["read calc.py", "fix add", "run check"],
                               "files": ["calc.py"], "size": "small", "risk": "low", "unclear": ""})}
FIX = [
    {"tools": [("todo", {"items": [{"text": "fix add"}, {"text": "check it"}]})]},
    {"tools": [("read_file", {"path": "calc.py"})]},
    {"tools": [("edit_file", {"path": "calc.py", "old_text": "return a - b", "new_text": "return a + b"})]},
    {"tools": [("run", {"command": "python3 check.py"})]},
    {"tools": [("done", {"summary": "add() now adds instead of subtracting.", "tests_pass": True})]},
]


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def calc(tmp_path):
    """A small git project with a bug: add() subtracts."""
    root = tmp_path / "home" / "calc"
    root.mkdir(parents=True)
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "check.py").write_text("from calc import add\nassert add(2, 2) == 4, 'add is wrong'\nprint('ok')\n")
    (root / ".env").write_text("TOKEN=secret\n")
    git(root, "init", "-q", "-b", "main")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "add", "calc.py", "check.py")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "start")
    return root


@pytest.fixture(autouse=True)
def no_restarts(monkeypatch):
    monkeypatch.setenv("BUDDY_NO_RESTART", "1")
    monkeypatch.setenv("BUDDY_TRASH", str(Path(os.environ.get("TMPDIR", "/tmp")) / "buddy-test-trash"))


def board(settings, llm, said=None):
    async def announce(text, listen=False, pending=None):
        if said is not None:
            said.append((text, pending))
    return CodeBoard(settings.data_dir, llm, settings, announce=announce)


async def build(b, job):
    b.start_build(job)
    await b.tasks[job["id"]]


# ---------- the price gate, through Buddy's brain ----------
def test_no_model_is_called_for_a_coding_job_before_a_yes(settings, apis, claude, calc):
    brain = make_brain(settings, apis, claude)
    fake = Script([PLAN] + FIX)
    brain.llm = fake
    brain._projects = pj.Projects(settings, home=calc.parent)
    brain._projects.add("calc", calc)
    conv = Conversation()

    async def go():
        result, said, _ = await brain._run_tool("code", {"action": "start", "task": "fix the add function in calc",
                                                         "project": "calc"}, conv, {})
        assert "Shall I plan it?" in said and "pence" in said or "penny" in said
        assert fake.calls == [] and conv.pending["intent"] == "code_plan"
        r = await brain.handle("no thanks", conv)
        assert "Nothing was spent" in r.text and fake.calls == []
        await brain._run_tool("code", {"action": "start", "task": "fix the add function in calc", "project": "calc"}, conv, {})
        r = await brain.handle("yes", conv)
        assert len(fake.calls) == 1 and fake.calls[0]["tools"] is False        # the plan: one call, no tools
        assert "Here's the plan" in r.text and r.text.endswith("Shall I build it?")
        assert conv.pending["intent"] == "code_build"
        r = await brain.handle("yes please", conv)
        assert "On it" in r.text
        job = brain.coder.latest()
        await brain.coder.tasks[job["id"]]
        return job
    job = run(go())
    assert job["status"] == "built" and len(fake.calls) == 6
    assert (calc / "calc.py").read_text().count("a - b") == 1        # your project untouched until you keep it


def test_firmware_and_too_dear_jobs_are_turned_down_without_spending(settings, apis, claude, calc):
    brain = make_brain(settings, apis, claude)
    brain.llm = fake = Script()
    brain._projects = pj.Projects(settings, home=calc.parent)
    brain._projects.add("calc", calc)
    conv = Conversation()
    _, said, _ = run(brain._run_tool("code", {"action": "start", "task": "change the firmware so the light ring is green"}, conv, {}))
    assert "flash" in said and conv.pending is None
    settings.update({"coding_daily_budget_gbp": 0.0001})
    _, said, _ = run(brain._run_tool("code", {"action": "start", "task": "fix the add function in calc", "project": "calc"}, conv, {}))
    assert "budget" in said and conv.pending is None and fake.calls == []


# ---------- the loop, on a copy ----------
def test_the_build_works_on_its_own_branch_and_keep_puts_it_in_the_project(settings, calc):
    said = []
    b = board(settings, Script(FIX), said)
    job = b.create("fix the add function", "calc", calc)
    run(build(b, job))
    assert job["status"] == "built" and job["branch"].startswith("buddy/fix-the-add-function")
    assert "a + b" in (Path(job["work"]) / "calc.py").read_text()
    assert "a - b" in (calc / "calc.py").read_text()               # not yet
    assert job["changed"] == ["calc.py"] and job["commit"]
    text, pending = said[-1]
    assert text.startswith("Done: add() now adds") and "Keep it?" in text and pending["intent"] == "code_keep"
    kinds = [e["kind"] for e in b.events(job["id"])]
    assert {"todo", "look", "edit", "run", "finish"} <= set(kinds)
    edit = next(e for e in b.events(job["id"]) if e["kind"] == "edit")
    assert "-    return a - b" in edit["diff"] and "+    return a + b" in edit["diff"]
    msg = run(b.keep(job))
    assert "Kept" in msg and "a + b" in (calc / "calc.py").read_text()
    msg = run(b.undo(job))
    assert "Undone" in msg and "a - b" in (calc / "calc.py").read_text()


def test_a_folder_without_git_is_backed_up_and_undo_puts_it_back(settings, tmp_path):
    root = tmp_path / "plain"
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "check.py").write_text("from calc import add\nassert add(2, 2) == 4\n")
    steps = FIX[:3] + [{"tools": [("write_file", {"path": "notes.txt", "content": "fixed\n"})]}, FIX[4]]
    b = board(settings, Script(steps))
    job = b.create("fix the add function", "plain", root)
    run(build(b, job))
    assert job["status"] == "built" and not job["git"] and "a + b" in (root / "calc.py").read_text()
    assert "Undone" in run(b.undo(job))
    assert "a - b" in (root / "calc.py").read_text() and not (root / "notes.txt").exists()


def test_the_tools_refuse_anything_unsafe(settings, calc, tmp_path):
    b = board(settings, Script())
    job = b.create("fix the add function", "calc", calc)
    job.update(git=False)
    state = {"changed_lines": 0, "created": set(), "tests": None, "done": None}

    def tool(name, **a):
        return run(b._tool(job, calc, name, a, state))
    assert tool("read_file", path=".env").startswith("refused")
    assert tool("read_file", path="../../etc/passwd").startswith("refused")
    assert tool("edit_file", path="../outside.py", old_text="x", new_text="y").startswith("refused")
    for bad in ("rm -rf .", "git push", "git reset --hard", "ls | sh", "python3 -c print(1)", "curl http://x.com",
                "git commit -m x", "npm install left-pad", "python3 check.py ../../x"):
        assert tool("run", command=bad).startswith("refused"), bad
    assert tool("write_file", path="calc.py", content="oops").startswith("calc.py already exists")
    assert "appears" in tool("edit_file", path="check.py", old_text="add", new_text="sum") or \
        "isn't in" in tool("edit_file", path="check.py", old_text="nothing like this", new_text="x")
    assert tool("search", pattern="TOKEN") == "no matches"          # secrets are never searched
    assert "calc.py" in tool("list_files") and ".env" not in tool("list_files")


def test_buddys_own_protected_files_cant_be_changed_by_voice(settings, tmp_path):
    root = tmp_path / "server"
    (root / "buddy").mkdir(parents=True)
    (root / "buddy" / "spend.py").write_text("PRICES = 1\n")
    (root / "buddy" / "weather.py").write_text("WORD = 'cold'\n")
    b = board(settings, Script())
    job = b.create("make the weather say chilly", "buddy", root, is_self=True)
    job.update(git=True)
    state = {"changed_lines": 0, "created": set(), "tests": None, "done": None}
    out = run(b._tool(job, root, "edit_file", {"path": "buddy/spend.py", "old_text": "PRICES = 1", "new_text": "PRICES = 0"}, state))
    assert out.startswith("refused") and "protected" in out
    out = run(b._tool(job, root, "edit_file", {"path": "buddy/weather.py", "old_text": "'cold'", "new_text": "'chilly'"}, state))
    assert out.startswith("changed")
    assert is_protected("buddy/coder.py") and is_protected("../firmware/buddy/buddy_main.cpp") and not is_protected("buddy/weather.py")


def test_a_job_stops_and_asks_at_the_price_it_said(settings, calc):
    said = []
    dear = {"input_tokens": 400_000, "output_tokens": 20_000}       # far more than a small job should take
    b = board(settings, Script([{"tools": [("read_file", {"path": "calc.py"})], "usage": dear}] * 5), said)
    job = b.create("fix the add function", "calc", calc)
    run(build(b, job))
    assert job["status"] == "over_budget" and job["spent_usd"] >= job["cap_usd"]
    text, pending = said[-1]
    assert "the limit I said" in text and pending == {"intent": "code_more", "job": job["id"]}


def test_a_job_cant_change_more_than_400_lines(settings, calc):
    big = "\n".join(f"x{i} = {i}" for i in range(450))
    b = board(settings, Script([{"tools": [("write_file", {"path": "big.py", "content": big})]}]))
    job = b.create("fix the add function", "calc", calc)
    state = {"changed_lines": 0, "created": set(), "tests": None, "done": None}
    out = run(b._tool(job, calc, "write_file", {"path": "big.py", "content": big}, state))
    assert out.startswith("refused") and "400" in out


def test_the_plan_gives_a_sharper_price_from_the_files_it_names(settings, calc):
    fake = Script([PLAN])
    b = board(settings, fake)
    job = b.create("fix the add function", "calc", calc)
    run(b.plan(job))
    assert job["status"] == "planned" and job["plan"]["files"] == ["calc.py"] and job["spent_usd"] > 0
    words = b.plan_words(job)
    assert words.startswith("Here's the plan: Fix add() in calc.py so it adds.") and "Building it should cost" in words


def test_a_restart_mid_job_never_carries_on_by_itself(settings, calc):
    b = board(settings, Script())
    job = b.create("fix the add function", "calc", calc)
    job["status"] = "building"
    b.save(job)
    again = CodeBoard(settings.data_dir, Script(), settings)
    assert again.jobs[job["id"]]["status"] == "stopped"


# ---------- Buddy itself: live, with a way back ----------
def test_putting_a_change_to_buddy_live_keeps_the_old_files_and_undo_puts_them_back(settings, tmp_path):
    home = tmp_path / "Buddy"
    (home / "server" / "buddy").mkdir(parents=True)
    (home / "server" / "buddy" / "weather.py").write_text("WORD = 'cold'\n")
    work = tmp_path / "work"
    (work / "server" / "buddy").mkdir(parents=True)
    (work / "server" / "buddy" / "weather.py").write_text("WORD = 'chilly'\n")
    (work / "server" / "buddy" / "extra.py").write_text("NEW = 1\n")
    b = CodeBoard(settings.data_dir, Script(), settings, buddy_home=home)
    job = b.create("make the weather say chilly", "buddy", home / "server", is_self=True)
    job.update(status="built", git=True, work=str(work), commit="abc", summary="The weather says chilly.",
               changed=["buddy/weather.py", "buddy/extra.py"], changed_top=["server/buddy/weather.py", "server/buddy/extra.py"],
               tests={"ok": False, "summary": "1 failed"})
    assert "tests didn't pass" in b.install_problem(job)
    job["tests"] = {"ok": True, "summary": "12 passed"}
    assert b.install_problem(job) == ""
    run(b.install(job))
    assert (home / "server" / "buddy" / "weather.py").read_text() == "WORD = 'chilly'\n"
    assert job["status"] == "installed" and (settings.data_dir / "self" / "pending.json").exists()
    assert "I'm back, with the change live" in b.after_restart()
    run(b.undo(job))
    assert (home / "server" / "buddy" / "weather.py").read_text() == "WORD = 'cold'\n"
    assert not (home / "server" / "buddy" / "extra.py").exists()


def test_a_protected_change_only_goes_live_from_the_web_page(settings, tmp_path):
    home = tmp_path / "Buddy"
    (home / "server" / "buddy").mkdir(parents=True)
    b = CodeBoard(settings.data_dir, Script(), settings, buddy_home=home)
    job = b.create("let you spend more", "buddy", home / "server", is_self=True)
    job.update(status="built", tests={"ok": True}, changed_top=["server/buddy/spend.py"])
    assert "protected" in b.install_problem(job)
    assert b.install_problem(job, from_web=True) == ""
    job["changed_top"] = ["firmware/buddy/buddy_main.cpp"]
    assert b.install_problem(job, from_web=True)


def test_a_change_that_didnt_start_is_reported_as_put_back(settings, tmp_path):
    b = CodeBoard(settings.data_dir, Script(), settings, buddy_home=tmp_path)
    job = b.create("something", "buddy", tmp_path, is_self=True)
    (settings.data_dir / "self").mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "self" / "pending.json").write_text(json.dumps({"job": job["id"], "at": 0}))
    (settings.data_dir / "code" / job["id"] / "health").write_text("rolled_back\n")
    assert "put the old version back" in b.after_restart()
    assert b.jobs[job["id"]]["status"] == "rolled_back" and b.after_restart() == ""


# ---------- GitHub (a fake gh) ----------
class FakeGH:
    def __init__(self):
        self.ran = []

    async def __call__(self, argv, cwd=None, timeout=60):
        self.ran.append(argv)
        if argv[:3] == ["gh", "api", "user"]:
            return 0, "wellsdj\n"
        if argv[:3] == ["gh", "repo", "list"]:
            return 0, json.dumps([{"name": "alexa-buddy", "description": "Buddy", "url": "https://github.com/x/alexa-buddy"},
                                  {"name": "weather-app", "description": "", "url": "https://github.com/x/weather-app"}])
        if argv[:3] == ["git", "remote", "get-url"]:
            return 0, "https://github.com/wellsdj/calc.git\n"
        if argv[:2] == ["git", "push"]:
            return 0, ""
        if argv[:3] == ["gh", "pr", "create"]:
            return 0, "https://github.com/wellsdj/calc/pull/7\n"
        if argv[:3] == ["gh", "repo", "clone"]:
            Path(argv[4]).mkdir(parents=True)
            return 0, ""
        return 0, "[]"


def test_github_lists_repos_and_clones_into_buddy_projects(tmp_path):
    fake = FakeGH()
    gh = GitHub(runner=fake)
    assert [r["name"] for r in run(gh.repos())] == ["alexa-buddy", "weather-app"]
    dest = run(gh.clone("weather app", tmp_path))
    assert dest == tmp_path / "weather-app" and dest.is_dir()
    assert ["gh", "repo", "clone", "wellsdj/weather-app", str(dest)] in fake.ran
    with pytest.raises(GitHubError):
        run(gh.clone("nothing like it", tmp_path))


def test_github_pull_requests_only_from_buddys_own_branches_and_never_forced(tmp_path):
    fake = FakeGH()
    gh = GitHub(runner=fake)
    url = run(gh.open_pr(tmp_path, "buddy/fix-add-12345", "Buddy: fix add", "body"))
    assert url == "https://github.com/wellsdj/calc/pull/7"
    push = next(a for a in fake.ran if a[:2] == ["git", "push"])
    assert push == ["git", "push", "-u", "origin", "buddy/fix-add-12345:buddy/fix-add-12345"]
    assert not any("--force" in a or "-f" in a for a in fake.ran)
    for bad in ("main", "buddy/main", "feature/x", "buddy/../main"):
        with pytest.raises(GitHubError):
            run(gh.open_pr(tmp_path, bad, "x", "y"))


def test_github_news_in_words():
    said = news_text({"name": "calc", "commits": [{"msg": "Fix add"}], "pulls": [{"title": "Buddy: fix add"}], "issues": []})
    assert said == 'On calc: the latest change was "Fix add"; 1 open pull request, the newest "Buddy: fix add"; no open issues.'


# ---------- your files, read-only ----------
def test_files_can_be_found_and_read_but_never_private_ones(tmp_path):
    home = tmp_path / "home"
    (home / "Documents" / "Work").mkdir(parents=True)
    (home / "Documents" / "Work" / "My CV 2026.md").write_text("# My CV\nExperience...")
    (home / "Documents" / "passwords.txt").write_text("hunter2")
    (home / "Downloads").mkdir()
    (home / "Downloads" / "notes.txt").write_text("buy milk")
    (home / "Library").mkdir()
    (home / "Library" / "cv.txt").write_text("not this one")
    hf = HomeFiles(home=home)
    hits = hf.find("cv")
    assert [hf.show(h) for h in hits] == ["Documents/Work/My CV 2026.md"]
    assert "Experience" in hf.read("Documents/Work/My CV 2026.md")
    assert hf.list("Downloads") == ["notes.txt"]
    for bad in ("Documents/passwords.txt", "Library/cv.txt", "/etc/hosts", "../outside.txt"):
        with pytest.raises(NotAllowed):
            hf.read(bad)
    assert hf.find("passwords") == []
