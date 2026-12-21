"""Plan S phase 5: go back to the last version in under a minute.

Before every update the installer keeps a copy of the code that is about to be replaced (the code only: not your data,
the voice models or the Python install), in ~/Buddy/.releases/, newest three. "Go back" puts the newest copy back, after
keeping the current one too, so going back is itself undoable.

Plain standard library only, so the installer can run it from the freshly downloaded copy:
    python3 releases.py snapshot ~/Buddy      python3 releases.py rollback ~/Buddy      python3 releases.py list ~/Buddy
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tarfile
import time
from pathlib import Path

KEEP = 3
SKIP_DIRS = {".releases", ".git", "__pycache__", ".venv", "data", "models", "node_modules", ".pytest_cache"}
SKIP_TOP = {"server/data", "server/.venv", "server/models"}  # (also by path: the names above could be code folders elsewhere)


def _skipped(rel: Path) -> bool:
    parts = rel.parts
    if rel.as_posix() in SKIP_TOP or any(rel.as_posix().startswith(s + "/") for s in SKIP_TOP):
        return True
    return any(p in (".releases", ".git", "__pycache__", ".pytest_cache") for p in parts) or rel.name == ".DS_Store"


def code_files(dest: Path) -> list[Path]:
    out = []
    for root, dirs, files in os.walk(dest):
        rel_root = Path(root).relative_to(dest)
        dirs[:] = [d for d in dirs if not _skipped(rel_root / d)]
        for f in files:
            rel = rel_root / f
            if not _skipped(rel):
                out.append(rel)
    return sorted(out)


def fingerprint(dest: Path) -> str:
    h = hashlib.sha256()
    for rel in code_files(dest):
        h.update(rel.as_posix().encode())
        try:
            h.update((dest / rel).read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:16]


def _index(dest: Path) -> list[dict]:
    try:
        return json.loads((dest / ".releases" / "index.json").read_text())
    except (OSError, json.JSONDecodeError):
        return []


def _write_index(dest: Path, rows: list[dict]) -> None:
    (dest / ".releases" / "index.json").write_text(json.dumps(rows, indent=1))


def list_releases(dest) -> list[dict]:
    """Oldest first. Each: {file, at, print, why}."""
    dest = Path(dest)
    return [r for r in _index(dest) if (dest / ".releases" / r["file"]).exists()]


def snapshot(dest, why: str = "before an update") -> dict | None:
    """Keep what's installed now. Nothing to keep on a first install, or if it's the same as the newest copy."""
    dest = Path(dest)
    if not (dest / "server" / "buddy").is_dir():
        return None
    fp = fingerprint(dest)
    rows = list_releases(dest)
    if rows and rows[-1]["print"] == fp:
        return None
    (dest / ".releases").mkdir(exist_ok=True)
    name = time.strftime("%Y%m%d-%H%M%S") + f"-{fp[:6]}.tar.gz"
    with tarfile.open(dest / ".releases" / name, "w:gz") as tar:
        for rel in code_files(dest):
            tar.add(dest / rel, arcname=rel.as_posix(), recursive=False)
    row = {"file": name, "at": time.time(), "print": fp, "why": why}
    rows.append(row)
    for old in rows[:-KEEP]:
        try:
            (dest / ".releases" / old["file"]).unlink()
        except OSError:
            pass
    _write_index(dest, rows[-KEEP:])
    return row


def _safe(member: tarfile.TarInfo, dest: Path) -> bool:
    target = (dest / member.name).resolve()
    return (member.isfile() and dest.resolve() in target.parents) and not _skipped(Path(member.name))


def rollback(dest) -> dict | None:
    """Put the newest kept copy back (keeping the current code first). Returns the copy used, or None if there is none."""
    dest = Path(dest)
    rows = list_releases(dest)
    if not rows:
        return None
    # The current code is kept too (so "go forward again" works), unless it is already the newest copy.
    target = rows[-1]
    current = fingerprint(dest)
    if current == target["print"] and len(rows) > 1:
        target = rows[-2]  # the newest copy is what's running already: go one further back
    elif current == target["print"]:
        return None
    snapshot(dest, why="before going back")
    with tarfile.open(dest / ".releases" / target["file"]) as tar:
        members = [m for m in tar.getmembers() if _safe(m, dest)]
        wanted = {m.name for m in members}
        for rel in code_files(dest):  # code the old version didn't have goes
            if rel.as_posix() not in wanted:
                try:
                    (dest / rel).unlink()
                except OSError:
                    pass
        for m in members:
            tar.extract(m, dest)
    return target


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] not in ("snapshot", "rollback", "list"):
        print("usage: releases.py snapshot|rollback|list <Buddy folder>")
        return 2
    cmd, dest = argv[1], Path(argv[2]).expanduser()
    if cmd == "snapshot":
        row = snapshot(dest)
        print("kept " + row["file"] if row else "nothing to keep")
    elif cmd == "list":
        for r in list_releases(dest):
            print(time.strftime("%d %b %H:%M", time.localtime(r["at"])), r["file"], r["why"])
    else:
        row = rollback(dest)
        if row is None:
            print("There's no earlier version kept.")
            return 1
        print("Went back to the version kept " + time.strftime("%d %b %H:%M", time.localtime(row["at"])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
