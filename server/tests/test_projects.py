"""1.5: real projects: folders Buddy may work in, BUDDY.MD, git and tests after a yes, secrets never opened,
and code review that tells you the size and asks which model for a big one."""
import asyncio
import subprocess

import pytest

from buddy import projects as pj
from buddy.brain import Conversation
from buddy.jobboard import JobBoard, Refused, check_command, is_write, run_builtin
from tests.test_claude import make_brain, claude_message, claude_text


def run(c):
    return asyncio.run(c)


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    (h / "github" / "my-app").mkdir(parents=True)
    (h / "github" / "my-app" / "main.py").write_text("print('hi')\n")
    (h / "Buddy").mkdir()
    (h / ".ssh").mkdir()
    return h


# ---------- what may run ----------
@pytest.mark.parametrize("cmd", ["git status", "git status -s", "git diff --stat", "git log --oneline -5", "git log -n 3", "git show HEAD",
                                 "git branch -a", "git add .", "git add main.py", "git commit -m \"fix the bug\"",
                                 "pytest -q", "python3 -m pytest -x tests", "pytest -k fast", "npm test", "npm run test"])
def test_project_commands_that_are_allowed(cmd, tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "main.py").write_text("")
    assert check_command(cmd, tmp_path)


@pytest.mark.parametrize("cmd", ["git push", "git push origin main", "git reset --hard", "git checkout .", "git clean -fd", "git rebase main",
                                 "git commit", "git commit --amend -m x", "git commit -a -m x", "git add /etc/passwd", "git add ../x",
                                 "git -c core.pager=sh status", "git diff --ext-diff", "git log --output=x", "git config user.name x",
                                 "git status; rm -rf .", "pytest -p evil", "pytest --rootdir=/", "pytest ../other", "python3 -c 'import os'",
                                 "python3 script.py", "npm install", "npm run build", "npm publish", "npx something", "curl http://x", "sh -c ls"])
def test_dangerous_project_commands_are_refused(cmd, tmp_path):
    with pytest.raises(Refused):
        check_command(cmd, tmp_path)


def test_changing_or_running_needs_a_yes_but_looking_does_not():
    assert is_write("git commit -m x") and is_write("git add .") and is_write("pytest -q") and is_write("npm test")
    assert not is_write("git status") and not is_write("git diff --stat") and not is_write("git log --oneline")


@pytest.mark.parametrize("name", [".env", ".env.local", "config/.env", "key.pem", "id_rsa", ".ssh/config", "secrets.json", "credentials.json", ".npmrc"])
def test_secrets_are_never_opened_read_or_written(name, tmp_path):
    for cmd in (f"cat {name}", f"grep password {name}", f"head {name}", f"write {name} x", f"append {name} x", f"replace {name} a b"):
        with pytest.raises(Refused):
            check_command(cmd, tmp_path)


def test_replace_changes_exactly_one_thing_and_keeps_a_backup(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x = 1\ny = 2\n")
    code, out = run_builtin(["replace", "a.py", "x = 1", "x = 5"], tmp_path, tmp_path / "bk")
    assert code == 0 and f.read_text() == "x = 5\ny = 2\n" and list((tmp_path / "bk").glob("a.py.*.bak"))
    assert run_builtin(["replace", "a.py", "nope", "z"], tmp_path)[0] == 1
    f.write_text("a\na\n")
    code, out = run_builtin(["replace", "a.py", "a", "b"], tmp_path)
    assert code == 1 and "2 times" in out and f.read_text() == "a\na\n"


# ---------- a job in a project ----------
def board(tmp_path, said=None):
    async def announce(text, listen=False):
        if said is not None:
            said.append(text)
    return JobBoard(tmp_path / "data", root=tmp_path / "BuddyTest", announce=announce)


def test_a_job_runs_in_the_project_folder_after_a_yes_and_git_really_works(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=proj, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=proj, check=True)
    (proj / "a.txt").write_text("one\n")
    b = board(tmp_path)
    job = b.create("commit it", [{"text": "stage", "command": "git add ."},
                                 {"text": "commit", "command": 'git commit -m "first"', "verify": "git log --oneline", "expect": "first"}],
                   root=proj, project="proj")
    assert job["status"] == "waiting_for_yes" and "in proj" in b.dry_run_text(job)

    async def go():
        b.go(job["id"])
        await b.tasks[job["id"]]
    run(go())
    assert job["status"] == "done" and job["steps"][1]["checked"] is True
    assert "first" in subprocess.run(["git", "log", "--oneline"], cwd=proj, capture_output=True, text=True).stdout


def test_a_job_cannot_use_a_project_folder_that_vanished(tmp_path):
    with pytest.raises(Refused):
        board(tmp_path).create("x", [{"text": "ls", "command": "ls"}], root=tmp_path / "gone")


def test_programs_get_no_keys_from_buddys_environment(tmp_path, monkeypatch):
    from buddy.jobboard import _clean_env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("GROQ_API_KEY", "gsk-secret")
    env = _clean_env()
    assert "ANTHROPIC_API_KEY" not in env and "GROQ_API_KEY" not in env and "PATH" in env


# ---------- the registry ----------
def test_only_folders_inside_home_and_not_secret_or_buddys_own_are_allowed(settings, home):
    P = pj.Projects(settings, home=home)
    assert P.check_path(home / "github" / "my-app")
    for bad in (home, home / ".ssh", home / "Buddy", home.parent, home / "nothere"):
        with pytest.raises(ValueError):
            P.check_path(bad)


def test_add_find_resolve_and_remove(settings, home):
    P = pj.Projects(settings, home=home)
    assert [p.name for p in P.locate("my app")] == ["my-app"]
    assert P.add("My App", home / "github" / "my-app") == "my app"
    assert P.resolve("my app")[1] == (home / "github" / "my-app").resolve() and P.resolve("app")[0] == "my app"
    assert "my app" in P.list_text() and "buddy test" in P.list_text()
    assert P.remove("my app") == "my app" and P.resolve("my app") is None


def test_buddy_md_is_read_and_appended(tmp_path):
    assert pj.notes(tmp_path) == ""
    assert pj.add_note(tmp_path, "never touch the build folder") == "BUDDY.MD"
    pj.add_note(tmp_path, "tests live in tests/")
    text = pj.notes(tmp_path)
    assert "never touch the build folder" in text and "tests live in tests/" in text


def test_gather_skips_secrets_generated_folders_and_huge_files(tmp_path):
    (tmp_path / "a.py").write_text("x" * 100)
    (tmp_path / ".env").write_text("KEY=1")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "b.js").write_text("y")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "c.py").write_text("z")
    (tmp_path / "big.py").write_text("q" * 70_000)
    (tmp_path / "pic.png").write_bytes(b"x")
    files, total = pj.gather(tmp_path)
    assert files == ["a.py"] and total == 100


def test_size_words_and_model_choice():
    assert pj.size_up(100) == "small" and pj.size_up(100_000) == "big" and pj.size_up(500_000) == "toobig"
    assert pj.pick_model("use sonnet") == "sonnet" and pj.pick_model("the free groq one") == "groq" and pj.pick_model("stay on haiku") == "haiku"
    assert pj.pick_model("hmm not sure") is None


# ---------- by voice ----------
def setup_brain(settings, apis, claude, home):
    brain = make_brain(settings, apis, claude)
    brain._projects = pj.Projects(settings, home=home)
    brain.board.root = home / "BuddyTest"
    return brain


def test_adding_a_project_asks_first_then_saves(settings, apis, claude, home):
    brain = setup_brain(settings, apis, claude, home)

    async def go():
        conv = Conversation()
        r, said, _ = await brain.tool_project({"action": "add", "name": "my app"}, conv, {})
        assert "Add my-app as a project" in said and conv.pending["intent"] == "project_add"
        assert brain.projects.resolve("my app") is None             # not yet: it needs the yes
        reply = await brain.handle("yes", conv)
        assert reply.text.startswith("Done. my app is a project")
    run(go())
    assert brain.projects.resolve("my app")


def test_a_secret_folder_is_refused_with_a_reason(settings, apis, claude, home):
    brain = setup_brain(settings, apis, claude, home)
    r, said, _ = run(brain.tool_project({"action": "add", "name": "x", "path": str(home / ".ssh")}, Conversation(), {}))
    assert "keys, settings or my own data" in said


def test_a_small_review_starts_at_once_on_haiku_with_medium_effort(settings, apis, claude, home):
    brain = setup_brain(settings, apis, claude, home)
    brain.projects.add("my app", home / "github" / "my-app")
    claude.script = [claude_message(claude_text("main.py prints hi and does nothing else. Add tests."))]
    said = []

    async def later(text, listen):
        said.append(text)
    brain.say_later = later

    async def go():
        r, s, _ = await brain.tool_project({"action": "review", "name": "my app", "focus": "find bugs"}, Conversation(), {})
        assert "Reviewing my app" in s and "Haiku" in s
        job = brain.board.latest()
        await brain.board.tasks[job["id"]]
        return job
    job = run(go())
    body = claude.requests[-1]
    assert body["model"] == "claude-haiku-5-5" and body["output_config"] == {"effort": "medium"}
    assert "main.py" in str(body["messages"])
    assert job["status"] == "done" and any("Add tests" in x for x in said)


def test_a_big_review_tells_you_the_size_and_asks_which_model(settings, apis, claude, home):
    brain = setup_brain(settings, apis, claude, home)
    brain.projects.add("my app", home / "github" / "my-app")
    for i in range(5):
        (home / "github" / "my-app" / f"m{i}.py").write_text("x = 1\n" * 4000)       # ~24k chars each
    claude.script = [claude_message(claude_text("Sound overall."))]

    async def later(text, listen):
        pass
    brain.say_later = later

    async def go():
        conv = Conversation()
        r, s, _ = await brain.tool_project({"action": "review", "name": "my app"}, conv, {})
        assert "That's a big one" in s and "Sonnet 5.5" in s and "Groq" in s and "Haiku" in s
        assert conv.pending["intent"] == "model_choice" and not claude.requests
        reply = await brain.handle("go with sonnet please", conv)
        assert "Sonnet 5.5" in reply.text
        job = brain.board.latest()
        await brain.board.tasks[job["id"]]
    run(go())
    assert claude.requests[-1]["model"] == "claude-sonnet-5-5"


def test_a_vague_answer_to_a_big_review_defaults_to_sonnet_and_no_cancels(settings, apis, claude, home):
    brain = setup_brain(settings, apis, claude, home)
    brain.projects.add("my app", home / "github" / "my-app")
    for i in range(2):
        (home / "github" / "my-app" / f"b{i}.py").write_text("x = 1\n" * 9000)

    async def later(text, listen):
        pass
    brain.say_later = later

    async def go():
        conv = Conversation()
        await brain.tool_project({"action": "review", "name": "my app"}, conv, {})
        assert "won't review" in (await brain.handle("nope, leave it", conv)).text
        assert brain.board.latest() is None
        await brain.tool_project({"action": "review", "name": "my app"}, conv, {})
        r = await brain.handle("hmm whatever you think", conv)
        assert "Sonnet 5.5" in r.text
        brain.board.stop(brain.board.latest()["id"])
        await asyncio.sleep(0)
    run(go())


def test_too_big_is_refused_and_asks_for_a_smaller_piece(settings, apis, claude, home):
    brain = setup_brain(settings, apis, claude, home)
    brain.projects.add("my app", home / "github" / "my-app")
    for i in range(12):
        (home / "github" / "my-app" / f"h{i}.py").write_text("x = 1\n" * 10000)
    r, s, _ = run(brain.tool_project({"action": "review", "name": "my app"}, Conversation(), {}))
    assert "too big to review in one go" in s and not claude.requests and brain.board.latest() is None


def test_the_groq_choice_uses_the_bigger_model_and_refuses_what_it_cannot_take(settings, apis, claude, home):
    brain = setup_brain(settings, apis, claude, home)
    brain.projects.add("my app", home / "github" / "my-app")
    calls = []

    class FakeGroq:
        def ready(self):
            return True

        async def small(self, system, prompt, **kw):
            calls.append(kw)
            return "Looks fine."
    brain.groq = FakeGroq()

    async def later(text, listen):
        pass
    brain.say_later = later

    async def go():
        conv = Conversation()
        conv.pending = {"intent": "model_choice", "project": "my app", "focus": "", "only": []}
        await brain.handle("the free groq one", conv)
        job = brain.board.latest()
        await brain.board.tasks[job["id"]]
        return job
    job = run(go())
    assert calls[0]["model"] == "openai/gpt-oss-120b" and job["status"] == "done" and not claude.requests
    (home / "github" / "my-app" / "huge.py").write_text("x = 1\n" * 9000)

    async def go2():
        from buddy.llm import LLMError
        step = {"think": "r", "attach": ["huge.py", "main.py"], "model": "groq", "words": 100}
        with pytest.raises(LLMError, match="pick Sonnet"):
            await pj.run_model_step(step, home / "github" / "my-app", llm=None, groq=brain.groq, settings=settings)
    run(go2())


def test_review_rules_from_buddy_md_are_given_to_the_model(settings, apis, claude, home):
    brain = setup_brain(settings, apis, claude, home)
    root = home / "github" / "my-app"
    pj.add_note(root, "we use tabs, never spaces")
    claude.script = [claude_message(claude_text("ok"))]
    step = {"think": "review", "attach": ["main.py"], "model": "haiku", "words": 100}
    run(pj.run_model_step(step, root, llm=brain.llm, groq=None, settings=settings))
    assert "we use tabs, never spaces" in str(claude.requests[-1]["system"])


def test_quick_phrases():
    from datetime import datetime
    from buddy import intents
    now = datetime(2026, 12, 19, 10, 0)
    assert intents.match("what projects do you know", now).name == "project"
    i = intents.match("review my alexa buddy project", now)
    assert i.name == "project" and i.args["name"] == "alexa buddy"
    assert intents.match("code review the buddy code", now).args["name"] == "buddy"
    assert intents.match("review my homework", now) is None
