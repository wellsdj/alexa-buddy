"""Your files, read-only (Plan D, Buddy 2): "find my CV", "what's in Downloads?", "read me the notes on my desktop".

Buddy may look in Documents, Desktop and Downloads (and your projects and ~/BuddyTest), and read ordinary text files.
Never Library, keys, passwords, .env files, photos, mail, or anything that looks secret. Changing files stays inside
projects and ~/BuddyTest (the job tool and the coder); deleting always goes to the Trash. What it reads goes to Claude
to answer you, like anything else you ask about.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .jobboard import SENSITIVE

PLACES = ("Documents", "Desktop", "Downloads")
NEVER = re.compile(r"(^|/)(Library|\.ssh|\.aws|\.gnupg|\.config|\.Trash|Pictures|Photos Library\.photoslibrary|"
                   r"Music|Movies|Applications|Mail|Messages|Keychains?|1Password[^/]*|Bitwarden|Buddy|\.claude|"
                   r"node_modules|\.git|\.venv|venv)(/|$)", re.I)
SECRETISH = re.compile(r"(password|passwd|secret|token|api[_ -]?key|private[_ -]?key|recovery|seed[_ -]?phrase|bank|"
                       r"passport|tax|payslip)", re.I)
TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".json", ".py", ".js", ".ts", ".html", ".css", ".yml", ".yaml", ".toml",
            ".ini", ".log", ".rtf", ".tex", ".sh", ".c", ".cpp", ".h", ".swift", ".java", ".go", ".rs", ".sql", ".xml"}
MAX_READ = 20_000
MAX_FIND = 20


class NotAllowed(Exception):
    pass


class HomeFiles:
    def __init__(self, home: Path | None = None, extra: list[Path] | None = None):
        self.home = (home or Path.home()).resolve()
        self.extra = [Path(p).resolve() for p in (extra or [])]

    def roots(self) -> list[Path]:
        out = [self.home / p for p in PLACES if (self.home / p).is_dir()]
        return out + [p for p in self.extra if p.is_dir()]

    def check(self, path: str | Path) -> Path:
        raw = os.path.expanduser(str(path))
        p = (Path(raw) if os.path.isabs(raw) else self.home / raw).resolve()
        if not any(p == r or r in p.parents for r in self.roots()):
            raise NotAllowed("I can only look in Documents, Desktop, Downloads and your projects")
        rel = str(p.relative_to(self.home)) if self.home in p.parents else p.name
        if NEVER.search(rel) or SENSITIVE.search(rel) or SECRETISH.search(p.name):
            raise NotAllowed("that looks private (keys, passwords, money or ID), so I won't open it")
        return p

    def find(self, query: str, where: str = "") -> list[Path]:
        """Files whose names contain all the words asked for, newest first."""
        words = [w for w in re.findall(r"[a-z0-9]+", (query or "").lower()) if w not in ("my", "the", "a", "file")]
        if not words:
            return []
        bases = [self.check(where)] if where else self.roots()
        found: list[tuple[float, Path]] = []
        for base in bases:
            for dirpath, dirnames, filenames in os.walk(base):
                depth = len(Path(dirpath).relative_to(base).parts)
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and not NEVER.search(d) and depth < 5]
                for fn in filenames:
                    low = fn.lower()
                    if fn.startswith(".") or not all(w in low for w in words) or SECRETISH.search(fn) or SENSITIVE.search(fn):
                        continue
                    p = Path(dirpath) / fn
                    try:
                        found.append((p.stat().st_mtime, p))
                    except OSError:
                        continue
                if len(found) > 500:
                    break
        found.sort(key=lambda x: -x[0])
        return [p for _, p in found[:MAX_FIND]]

    def list(self, where: str) -> list[str]:
        p = self.check(where)
        if not p.is_dir():
            raise NotAllowed("that isn't a folder")
        items = []
        for c in sorted(p.iterdir(), key=lambda c: -c.stat().st_mtime if c.exists() else 0)[:60]:
            if c.name.startswith(".") or NEVER.search(c.name):
                continue
            items.append(c.name + ("/" if c.is_dir() else ""))
        return items

    def read(self, path: str) -> str:
        p = self.check(path)
        if not p.is_file():
            raise NotAllowed("that file isn't there")
        if p.suffix.lower() not in TEXT_EXT:
            raise NotAllowed(f"I can only read text files, not {p.suffix or 'that kind of file'}")
        text = p.read_text(errors="replace")
        return text if len(text) <= MAX_READ else text[:MAX_READ] + "\n...(the rest is cut off)"

    def show(self, p: Path) -> str:
        try:
            return str(p.relative_to(self.home))
        except ValueError:
            return str(p)
