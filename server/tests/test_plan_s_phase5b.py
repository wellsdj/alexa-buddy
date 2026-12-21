"""Plan S phase 5: rollback. The installer keeps the code it replaces; "go back" puts it back, and keeps your data alone."""
from __future__ import annotations

import subprocess
import sys
import tarfile

import pytest

from buddy import releases


def make(dest, version="one", extra=None):
    (dest / "server" / "buddy").mkdir(parents=True, exist_ok=True)
    (dest / "server" / "buddy" / "hub.py").write_text(f"VERSION = '{version}'\n")
    (dest / "server" / "web").mkdir(parents=True, exist_ok=True)
    (dest / "server" / "web" / "index.html").write_text(f"<p>{version}</p>")
    (dest / "install.sh").write_text("#!/bin/bash\n")
    for rel, text in (extra or {}).items():
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        (dest / rel).write_text(text)


def private(dest):
    """Things that must never be touched or kept."""
    for rel in ("server/data/chats.jsonl", "server/data/secrets.json", "server/.venv/lib/x.py", "server/models/big.onnx",
                "server/buddy/__pycache__/hub.cpython.pyc", ".DS_Store"):
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        (dest / rel).write_text("private " + rel)


def test_a_first_install_has_nothing_to_keep(tmp_path):
    assert releases.snapshot(tmp_path) is None and releases.list_releases(tmp_path) == []


def test_the_copy_holds_code_only(tmp_path):
    make(tmp_path)
    private(tmp_path)
    row = releases.snapshot(tmp_path)
    with tarfile.open(tmp_path / ".releases" / row["file"]) as tar:
        names = tar.getnames()
    assert "server/buddy/hub.py" in names and "install.sh" in names and "server/web/index.html" in names
    assert not any(n.startswith(("server/data", "server/.venv", "server/models", ".releases")) or "__pycache__" in n
                   or n.endswith(".DS_Store") for n in names)


def test_the_same_code_is_not_kept_twice(tmp_path):
    make(tmp_path)
    assert releases.snapshot(tmp_path) and releases.snapshot(tmp_path) is None
    assert len(releases.list_releases(tmp_path)) == 1


def test_only_the_newest_three_are_kept(tmp_path):
    for v in ("a", "b", "c", "d", "e"):
        make(tmp_path, v)
        releases.snapshot(tmp_path)
    rows = releases.list_releases(tmp_path)
    assert len(rows) == 3 and len(list((tmp_path / ".releases").glob("*.tar.gz"))) == 3


def test_going_back_restores_the_old_code_removes_new_files_and_leaves_data_alone(tmp_path):
    make(tmp_path, "one")
    private(tmp_path)
    releases.snapshot(tmp_path)  # the installer does this just before an update...
    make(tmp_path, "two", extra={"server/buddy/new_feature.py": "x = 1\n"})  # ...which then replaces the code
    got = releases.rollback(tmp_path)
    assert got is not None
    assert "one" in (tmp_path / "server/buddy/hub.py").read_text()
    assert not (tmp_path / "server/buddy/new_feature.py").exists()
    assert (tmp_path / "server/data/chats.jsonl").read_text() == "private server/data/chats.jsonl"
    assert (tmp_path / "server/models/big.onnx").exists() and (tmp_path / "server/.venv/lib/x.py").exists()


def test_going_back_can_be_undone_by_going_back_again(tmp_path):
    make(tmp_path, "one")
    releases.snapshot(tmp_path)
    make(tmp_path, "two")
    releases.rollback(tmp_path)  # now "one" is running, and "two" was kept
    assert "one" in (tmp_path / "server/buddy/hub.py").read_text()
    releases.rollback(tmp_path)  # back again
    assert "two" in (tmp_path / "server/buddy/hub.py").read_text()


def test_nothing_to_go_back_to(tmp_path):
    make(tmp_path)
    assert releases.rollback(tmp_path) is None
    releases.snapshot(tmp_path)
    assert releases.rollback(tmp_path) is None  # what's kept is what's running


def test_a_dodgy_copy_cannot_write_outside_the_folder(tmp_path):
    make(tmp_path / "buddy", "one")
    releases.snapshot(tmp_path / "buddy")
    make(tmp_path / "buddy", "two")
    row = releases.list_releases(tmp_path / "buddy")[-1]
    evil = tmp_path / "buddy" / ".releases" / row["file"]
    import io
    with tarfile.open(evil, "w:gz") as tar:
        data = b"owned"
        info = tarfile.TarInfo("../outside.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        info2 = tarfile.TarInfo("server/data/secrets.json")
        info2.size = len(data)
        tar.addfile(info2, io.BytesIO(data))
    releases.rollback(tmp_path / "buddy")
    assert not (tmp_path / "outside.txt").exists() and not (tmp_path / "buddy/server/data/secrets.json").exists()


def test_the_command_line_the_installer_uses(tmp_path):
    make(tmp_path, "one")
    script = releases.__file__
    run = lambda *a: subprocess.run([sys.executable, script, *a], capture_output=True, text=True)  # noqa: E731
    assert "kept" in run("snapshot", str(tmp_path)).stdout
    make(tmp_path, "two")
    assert run("list", str(tmp_path)).stdout.strip()
    assert "Went back" in run("rollback", str(tmp_path)).stdout
    assert "one" in (tmp_path / "server/buddy/hub.py").read_text()
    assert run("bogus", str(tmp_path)).returncode == 2


# ---------- saying it, and the endpoint ----------
def test_the_ways_of_asking_to_go_back():
    from datetime import datetime
    from buddy import intents
    for said in ("go back to the last version", "hey buddy go back to the previous version", "roll back", "rollback please",
                 "undo the last update", "go back to the working version", "Go back to your last version."):
        it = intents.match(said, datetime.now())
        assert it and it.name == "rollback", said
    for said in ("go back to the last song", "go back", "what version are you on", "undo", "go back to sleep"):
        it = intents.match(said, datetime.now())
        assert not (it and it.name == "rollback"), said


def test_saying_it_starts_it_and_says_so(settings, apis, claude, monkeypatch):
    import asyncio
    from tests.test_claude import make_brain
    from buddy.brain import Conversation
    brain = make_brain(settings, apis, claude)
    calls = []
    brain.rollback_fn = lambda: calls.append(1) or True
    reply = asyncio.run(brain.handle("go back to the last version", Conversation(), {}))
    assert calls == [1] and reply.intent == "rollback" and "about a minute" in reply.text
    brain.rollback_fn = lambda: False
    reply = asyncio.run(brain.handle("go back to the last version", Conversation(), {}))
    assert "no earlier version" in reply.text


def test_the_api_refuses_when_nothing_is_kept_and_starts_when_something_is(settings, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from buddy.main import create_app
    from buddy.skills import release
    started = []
    monkeypatch.setattr(release.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setattr(release, "HOME_DIR", tmp_path)
    c = TestClient(create_app(settings=settings))
    assert c.post("/api/rollback").status_code == 409 and not started
    make(tmp_path, "one")
    releases.snapshot(tmp_path)
    assert c.post("/api/rollback").status_code == 200 and len(started) == 1
    assert "rollback.sh" in started[0][0][2] and "sleep" in started[0][0][2]


def test_the_installer_keeps_a_copy_and_checks_the_new_version_started():
    from pathlib import Path
    sh = (Path(__file__).resolve().parents[2] / "install.sh").read_text()
    assert sh.index("releases.py") < sh.index('cp -R "$SRC/." "$DEST/"')  # kept BEFORE it is replaced
    assert "snapshot" in sh and "rollback" in sh and "/api/status" in sh


def test_the_release_gate_runs_its_checks_in_order_and_installs_only_when_idle():
    from pathlib import Path
    sh = (Path(__file__).resolve().parents[1] / "tools" / "release.sh").read_text()
    order = ["pytest", "buddy.replay", "merge --ff-only", "git push", "idle", "install_now"]
    at = [sh.index(x, sh.index("say \"1. branch")) for x in order]
    assert at == sorted(at)
    assert "--approve-replay" in sh and "--install-only" in sh and "rollback.sh" in sh
    assert "secrets" not in sh.lower() and "@" not in sh.replace("$@", "")  # nothing private in a public script
