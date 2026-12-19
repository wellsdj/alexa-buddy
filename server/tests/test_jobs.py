"""Jobs with a watcher (0.9) and Buddy knowing what they're doing (1.0). Real commands, but only in a temp folder."""
import asyncio
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from buddy import intents, jobboard
from buddy.brain import Conversation
from buddy.jobboard import JobBoard, Refused, check_command
from tests.test_claude import make_brain


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "BuddyTest"
    r.mkdir()
    (r / "a.txt").write_text("alpha\nbeta\n")
    (r / "b.txt").write_text("gamma\n")
    (r / "sub").mkdir()
    return r


def board(tmp_path, root, said=None):
    async def announce(text, listen=False):
        if said is not None:
            said.append(text)
    return JobBoard(tmp_path / "data", root=root, announce=announce)


# ---------- safety ----------
@pytest.mark.parametrize("cmd", ["rm a.txt", "ls | wc", "ls; rm a.txt", "cat a.txt > b.txt", "ls && ls", "ls $(whoami)",
                                 "find . -delete", "find . -exec rm {} ;", "cat /etc/passwd", "ls ..", "ls ~", "cat ../x",
                                 "sort -o out.txt a.txt", "python3 -c 1", "curl example.com", "sudo ls", "ls `pwd`"])
def test_unsafe_commands_are_refused(cmd, root):
    with pytest.raises(Refused):
        check_command(cmd, root)


@pytest.mark.parametrize("cmd", ["ls", "ls -la", "cat a.txt", "wc -l a.txt b.txt", "grep alpha a.txt", "find . -name '*.txt'",
                                 "du -sh .", "date", "pwd", "head -n 1 a.txt", "ls sub"])
def test_safe_commands_pass(cmd, root):
    assert check_command(cmd, root)


def test_a_refused_command_is_refused_at_planning_time(tmp_path, root):
    b = board(tmp_path, root)
    with pytest.raises(Refused):
        b.create("tidy", [{"text": "delete it", "command": "rm a.txt"}])
    assert not b.jobs


def test_too_many_steps_and_too_many_jobs(tmp_path, root):
    b = board(tmp_path, root)
    with pytest.raises(Refused):
        b.create("big", [{"text": "x"}] * (jobboard.MAX_STEPS + 1))

    async def go():
        b.create("one", [{"text": "n"}], plan_first=True)
        b.create("two", [{"text": "n"}], plan_first=True)
        with pytest.raises(Refused):
            b.create("three", [{"text": "n"}], plan_first=True)
    run(go())


# ---------- the watcher ----------
def test_a_job_runs_and_is_announced_once(tmp_path, root):
    said = []
    b = board(tmp_path, root, said)

    async def go():
        job = b.create("count the text files", [{"text": "list them", "command": "ls"},
                                                {"text": "count lines", "command": "wc -l a.txt"}])
        b.start(job["id"])
        await b.tasks[job["id"]]
        return job
    job = run(go())
    assert job["status"] == "done" and [s["status"] for s in job["steps"]] == ["done", "done"]
    assert "a.txt" in job["steps"][0]["output"] and job["steps"][1]["exit"] == 0
    assert len(said) == 1 and said[0].startswith("Done: count the text files")
    assert (tmp_path / "data/jobs" / job["id"] / "log.jsonl").read_text().count('"event": "step"') == 2


def test_independent_steps_run_side_by_side(tmp_path, root):
    b = board(tmp_path, root)

    async def go():
        job = b.create("two sleeps", [{"text": "a", "command": "ls", "parallel": True},
                                      {"text": "b", "command": "ls sub", "parallel": True},
                                      {"text": "c", "command": "pwd"}])
        batch = b._next_batch(job)
        assert [s["text"] for s in batch] == ["a", "b"]    # the two parallel ones together, then c alone
        b.start(job["id"])
        await b.tasks[job["id"]]
        return job
    assert run(go())["status"] == "done"


def test_a_failing_step_sticks_and_says_why(tmp_path, root):
    said = []
    b = board(tmp_path, root, said)

    async def go():
        job = b.create("read missing", [{"text": "read the file", "command": "cat nope.txt"}, {"text": "after", "command": "ls"}])
        b.start(job["id"])
        await b.tasks[job["id"]]
        return job
    job = run(go())
    assert job["status"] == "stuck" and job["steps"][1]["status"] == "todo"     # nothing ran after the failure
    assert "stuck" in said[0] and "read the file" in said[0]


def test_a_slow_command_is_killed(tmp_path, root, monkeypatch):
    monkeypatch.setattr(jobboard, "COMMAND_S", 0.2)
    monkeypatch.setattr(jobboard, "READ_ONLY", jobboard.READ_ONLY | {"sleep"})
    b = board(tmp_path, root)

    async def go():
        job = b.create("slow", [{"text": "wait", "command": "sleep 5"}])
        b.start(job["id"])
        await b.tasks[job["id"]]
        return job
    job = run(go())
    assert job["status"] == "stuck" and "longer than" in job["steps"][0]["output"]


def test_output_is_cut_to_four_kb(tmp_path, root):
    (root / "big.txt").write_text("x" * 20000)
    b = board(tmp_path, root)

    async def go():
        job = b.create("big", [{"text": "show", "command": "cat big.txt"}])
        b.start(job["id"])
        await b.tasks[job["id"]]
        return job
    assert len(run(go())["steps"][0]["output"]) < 4200


def test_the_time_cap_stops_a_job(tmp_path, root, monkeypatch):
    said = []
    b = board(tmp_path, root, said)
    monkeypatch.setattr(jobboard, "MAX_JOB_S", -1)

    async def go():
        job = b.create("late", [{"text": "x", "command": "ls"}])
        b.start(job["id"])
        await b.tasks[job["id"]]
        return job
    job = run(go())
    assert job["status"] == "failed" and "ten minutes" in said[0] and job["steps"][0]["status"] == "todo"


# ---------- state machine, recovery, watchdog ----------
def test_forbidden_transitions_are_refused(tmp_path, root):
    b = board(tmp_path, root)
    job = b.create("x", [{"text": "n"}], plan_first=True)
    b.stop(job["id"])
    with pytest.raises(Refused):
        b.go(job["id"])
    assert job["status"] == "stopped"


def test_a_restart_pauses_running_jobs_and_they_can_carry_on(tmp_path, root):
    async def first():
        b = board(tmp_path, root)
        job = b.create("survive", [{"text": "a", "command": "ls"}, {"text": "b", "command": "pwd"}])
        job["steps"][0]["status"] = "doing"       # cut off mid-step
        b._save(job)
        return job["id"]
    jid = run(first())
    b2 = board(tmp_path, root)
    assert [j["id"] for j in b2.recover()] == [jid]
    job = b2.jobs[jid]
    assert job["status"] == "paused" and job["note"] == "interrupted by a restart" and job["steps"][0]["status"] == "todo"

    async def finish():
        b2.go(jid)
        await b2.tasks[jid]
    run(finish())
    assert job["status"] == "done"


def test_the_watchdog_flags_a_silent_running_job(tmp_path, root):
    b = board(tmp_path, root)
    job = b.create("quiet", [{"text": "n"}], plan_first=True)
    b._set(job, "running")
    job["heartbeat"] = time.time() - 120
    assert b.stuck_jobs() == [job]
    b.mark_stuck(job)
    assert job["status"] == "stuck" and b.stuck_jobs() == []


# ---------- editing and steering ----------
def test_edits_between_steps(tmp_path, root):
    b = board(tmp_path, root)
    job = b.create("edit me", [{"text": "one", "command": "ls"}, {"text": "two", "command": "pwd"},
                               {"text": "three", "command": "date"}], plan_first=True)
    b.edit(job["id"], "skip", 2)
    b.edit(job["id"], "add", 1, text="peek", command="ls sub")
    b.edit(job["id"], "remove", 4)
    assert [s["text"] for s in job["steps"]] == ["peek", "one", "two"] or [s["text"] for s in job["steps"]][0] == "peek"
    with pytest.raises(Refused):
        b.edit(job["id"], "add", text="bad", command="rm a.txt")
    b.edit(job["id"], "goal", goal="a better goal")
    assert job["goal"] == "a better goal"


def test_pause_stops_between_steps_and_resume_finishes(tmp_path, root):
    b = board(tmp_path, root)

    async def go():
        job = b.create("p", [{"text": "a", "command": "ls"}, {"text": "b", "command": "pwd"}])
        b.pause(job["id"])
        b.start(job["id"])
        await b.tasks[job["id"]]
        assert job["status"] == "paused" and all(s["status"] == "todo" for s in job["steps"])
        b.go(job["id"])
        await b.tasks[job["id"]]
        return job
    assert run(go())["status"] == "done"


# ---------- awareness (1.0) ----------
def test_status_plan_and_why_come_from_the_record(tmp_path, root):
    b = board(tmp_path, root)
    job = b.create("sort", [{"text": "list files", "command": "ls"}, {"text": "count", "command": "wc -l a.txt"}],
                   plan_first=True)
    assert "2 steps planned, nothing run yet" in b.status_text(job)
    assert "1. list files (to do)" in b.plan_text(job)
    assert "hasn't run yet" in b.why(job, 1)

    async def go():
        b.go(job["id"])
        await b.tasks[job["id"]]
    run(go())
    assert "ran ls to list files. It worked and printed" in b.why(job, 1)
    assert b.status_text(job).startswith("sort: done. 2 of 2 steps done")


def test_the_prompt_block_exists_only_with_a_job(tmp_path, root):
    b = board(tmp_path, root)
    assert b.context_block() == ""
    job = b.create("count files", [{"text": "list", "command": "ls"}], plan_first=True)
    block = b.context_block()
    assert "count files" in block and "never from memory" in block and len(block) < 700
    b.stop(job["id"])
    job["heartbeat"] = time.time() - 3600
    assert b.context_block() == ""            # a job that ended long ago adds nothing


NOW = datetime(2026, 12, 19, 10, 0, tzinfo=ZoneInfo("Europe/London"))


@pytest.mark.parametrize("text,what", [("what are you doing", "status"), ("how's the job going", "status"),
                                       ("what's the plan", "plan"), ("pause the job", "pause"), ("stop the job", "stop")])
def test_the_questions_are_quick_commands(text, what):
    i = intents.match(text, NOW)
    assert i is not None and i.name == "job_status" and i.args["what"] == what


def test_carry_on_resumes_a_paused_job(settings, apis, claude, tmp_path, root):
    brain = make_brain(settings, apis, claude)
    brain._board = board(tmp_path, root)

    async def go():
        job = brain._board.create("resume me", [{"text": "a", "command": "ls"}])
        brain._board.pause(job["id"])
        reply = await brain.handle("carry on", Conversation())
        await brain._board.tasks[job["id"]]
        return job, reply
    job, reply = run(go())
    assert reply.text == "Carrying on with resume me." and job["status"] == "done" and not claude.requests


def test_asking_while_a_job_exists_costs_no_claude_call(settings, apis, claude, tmp_path, root):
    brain = make_brain(settings, apis, claude)
    brain._board = board(tmp_path, root)
    brain._board.create("count files", [{"text": "list", "command": "ls"}], plan_first=True)
    reply = run(brain.handle("what are you doing", Conversation()))
    assert "count files" in reply.text and "waiting for yes" in reply.text and not claude.requests


def test_asking_with_no_job_goes_to_claude_not_a_made_up_answer(settings, apis, claude):
    from tests.fakes import claude_message, claude_text
    claude.script.append(claude_message(claude_text("Nothing right now.")))
    brain = make_brain(settings, apis, claude)
    reply = run(brain.handle("what are you doing", Conversation()))
    assert reply.text == "Nothing right now." and claude.requests


def test_the_tool_starts_and_reports_a_job(settings, apis, claude, tmp_path, root):
    brain = make_brain(settings, apis, claude)
    brain._board = board(tmp_path, root)

    async def go():
        r, say, _ = await brain.tool_job({"action": "start", "goal": "look", "steps": [{"text": "list", "command": "ls"}]},
                                         Conversation(), {})
        assert r == "started" and "1 step" in say
        await brain._board.tasks[brain._board.latest()["id"]]
        s, _, _ = await brain.tool_job({"action": "status"}, Conversation(), {})
        assert "done" in s
        r, say, _ = await brain.tool_job({"action": "start", "goal": "bad", "steps": [{"text": "x", "command": "rm a.txt"}]},
                                         Conversation(), {})
        assert r.startswith("refused") and "can't" in say
    run(go())
