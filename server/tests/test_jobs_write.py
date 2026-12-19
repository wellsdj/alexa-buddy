"""1.2: the terminal can change files, but only in the allowed folder, never for good, planned first, and checked."""
import asyncio

import pytest

from buddy import jobboard
from buddy.brain import Conversation
from buddy.jobboard import JobBoard, Refused, check_command, is_write
from tests.test_claude import make_brain


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "BuddyTest"
    r.mkdir()
    (r / "a.txt").write_text("alpha\n")
    monkeypatch.setenv("BUDDY_TRASH", str(tmp_path / "Trash"))
    return r


def board(tmp_path, root, said=None):
    async def announce(text, listen=False):
        if said is not None:
            said.append(text)
    return JobBoard(tmp_path / "data", root=root, announce=announce)


def finish(b, job):
    async def go():
        b.go(job["id"])
        await b.tasks[job["id"]]
    run(go())


@pytest.mark.parametrize("cmd", ["rm a.txt", "rm -rf .", "mv a.txt ../x.txt", "cp a.txt /tmp/x", "mkdir ../outside", "touch ~/x",
                                 "trash ..", "trash .", "write ../x.txt hi", "append /etc/hosts hi", "mkdir -m 777 d", "cp -f a.txt b.txt",
                                 "mv a.txt", "mkdir", "write a.txt", "write b.txt hi > c.txt", "touch a.txt; rm a.txt", "chmod 777 a.txt",
                                 "dd if=/dev/zero of=x", "ln -s /etc x", "trash ls | cat"])
def test_dangerous_or_outside_changes_are_refused(cmd, root):
    with pytest.raises(Refused):
        check_command(cmd, root)


@pytest.mark.parametrize("cmd", ["mkdir proj", "mkdir -p proj/src", "touch proj/notes.txt", "cp a.txt b.txt", "mv a.txt c.txt",
                                 "write notes.txt hello there", "append a.txt more words", "trash a.txt", "cp -r sub sub2"])
def test_normal_changes_inside_the_folder_pass(cmd, root):
    assert check_command(cmd, root) and is_write(cmd)


def test_a_symlink_that_leads_outside_is_not_a_way_out(tmp_path, root):
    (tmp_path / "secret").mkdir()
    (root / "link").symlink_to(tmp_path / "secret")
    with pytest.raises(Refused):
        check_command("touch link/x", root)


def test_a_job_that_changes_files_is_planned_first_and_runs_only_after_a_yes(tmp_path, root):
    b = board(tmp_path, root)
    job = b.create("make a project", [{"text": "make the folder", "command": "mkdir proj"},
                                      {"text": "add a note", "command": "write proj/readme.txt hello"}])
    assert job["status"] == "waiting_for_yes" and job["writes"] and not (root / "proj").exists()
    assert "2 steps, 2 of them change files, none can delete for good" in b.dry_run_text(job)
    finish(b, job)
    assert job["status"] == "done" and (root / "proj/readme.txt").read_text() == "hello\n"


def test_a_long_job_is_planned_first_even_when_it_only_looks(tmp_path, root):
    b = board(tmp_path, root)
    job = b.create("lots of looking", [{"text": str(i), "command": "pwd"} for i in range(6)])
    assert job["status"] == "waiting_for_yes"
    short = b.create("a quick look", [{"text": "ls", "command": "ls"}])
    assert short["status"] == "running"


def test_nothing_is_overwritten_by_accident(tmp_path, root):
    (root / "b.txt").write_text("keep me\n")
    b = board(tmp_path, root)
    job = b.create("clobber", [{"text": "copy over", "command": "cp a.txt b.txt"}])
    finish(b, job)
    assert (root / "b.txt").read_text() == "keep me\n"          # cp -n: the existing file wins
    job2 = b.create("rewrite", [{"text": "write again", "command": "write a.txt new"}])
    finish(b, job2)
    assert job2["status"] == "stuck" and "already exists" in job2["steps"][0]["output"] and (root / "a.txt").read_text() == "alpha\n"


def test_trash_moves_things_instead_of_deleting_and_never_overwrites_the_trash(tmp_path, root):
    b = board(tmp_path, root)
    (tmp_path / "Trash").mkdir()
    (tmp_path / "Trash" / "a.txt").write_text("old trashed file")
    job = b.create("bin it", [{"text": "trash a.txt", "command": "trash a.txt"}])
    finish(b, job)
    assert job["status"] == "done" and not (root / "a.txt").exists()
    assert (tmp_path / "Trash" / "a.txt").read_text() == "old trashed file"      # the earlier one is untouched
    assert (tmp_path / "Trash" / "a 1.txt").read_text() == "alpha\n"             # this one is kept beside it


def test_a_step_is_done_only_when_its_check_passes(tmp_path, root):
    b = board(tmp_path, root)
    ok = b.create("checked", [{"text": "make it", "command": "mkdir proj", "verify": "ls proj", "sub": ["pick a name", "make it"]}])
    finish(b, ok)
    assert ok["status"] == "done" and ok["steps"][0]["checked"] is True and "with their own check" in b.finish_text(ok, True, "1 step done")
    bad = b.create("lying", [{"text": "touch it", "command": "touch real.txt", "verify": "cat nothere.txt"}])
    finish(b, bad)
    assert bad["status"] == "stuck" and bad["steps"][0]["status"] == "failed" and "check failed" in bad["steps"][0]["output"]
    expects = b.create("expects", [{"text": "write", "command": "write n.txt hello", "verify": "cat n.txt", "expect": "goodbye"}])
    finish(b, expects)
    assert expects["status"] == "stuck"


def test_a_check_can_only_look(tmp_path, root):
    b = board(tmp_path, root)
    with pytest.raises(Refused):
        b.create("sneaky", [{"text": "x", "command": "ls", "verify": "touch x"}])


def test_sub_steps_are_read_back(tmp_path, root):
    b = board(tmp_path, root)
    job = b.create("plan", [{"text": "make it", "command": "mkdir proj", "sub": ["pick a name", "make the folder"]},
                            {"text": "list", "command": "ls"}])
    assert b.details(job, 1) == "Step 1, make it: 1. pick a name; 2. make the folder."
    assert "single action" in b.details(job, 2) and "no step" in b.details(job, 9)


def test_saying_yes_to_the_plan_runs_it_and_no_cancels_it(settings, apis, claude, tmp_path, root):
    brain = make_brain(settings, apis, claude)
    brain._board = board(tmp_path, root)

    async def go(answer):
        conv = Conversation()
        r, say, _ = await brain.tool_job({"action": "start", "goal": "make proj", "steps": [
            {"text": "make it", "command": "mkdir proj"}]}, conv, {})
        assert "Want me to go?" in say and conv.pending["intent"] == "job_go"
        reply = await brain.handle(answer, conv)
        job = brain._board.latest()
        if job["id"] in brain._board.tasks:
            await brain._board.tasks[job["id"]]
        return reply, job
    reply, job = run(go("yes please"))
    assert job["status"] == "done" and (root / "proj").exists() and not claude.requests
    (root / "proj").rmdir()
    reply, job = run(go("no thanks"))
    assert job["status"] == "stopped" and not (root / "proj").exists() and "Nothing was changed" in reply.text


def test_the_folder_is_made_if_it_is_missing(tmp_path):
    root = tmp_path / "NotYet"
    b = board(tmp_path, root)
    b.create("look", [{"text": "ls", "command": "ls"}])
    assert root.exists()
