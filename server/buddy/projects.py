"""Real projects (1.5): folders Buddy may work in, their BUDDY.MD rules, and reviewing code with the right model.

A project is a folder you name (with a spoken yes). Buddy works only inside it, and never opens secrets (.env, keys).
BUDDY.MD in the folder holds your rules for Buddy there, like a CLAUDE.md: it's read whenever Buddy works on it.
Reviewing sends the code to Claude, so Buddy says how big it is first, and for a big one asks which model to use."""
from __future__ import annotations

import re
from pathlib import Path

from .jobboard import SENSITIVE, default_root
from .llm import LLMError

NOTES_NAMES = ("BUDDY.MD", "BUDDY.md", "Buddy.md", "buddy.md")
MAX_NOTES = 4000
SOURCE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".c", ".cpp", ".h", ".hpp", ".ino", ".go", ".rs", ".java",
              ".kt", ".swift", ".rb", ".sh", ".json", ".yml", ".yaml", ".toml", ".md", ".txt", ".sql"}
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "build", "dist", ".next", "target", "prebuilt", ".pio",
             ".idea", ".mypy_cache", ".pytest_cache", "data", "models"}
FILE_CAP = 60_000          # one file bigger than this is skipped (probably generated)
SMALL_CHARS = 40_000       # up to ~10k tokens: Haiku does it
BIG_CHARS = 160_000        # up to ~40k tokens: ask which model; more than this is too big for one go
GROQ_CHARS = 24_000        # Groq's free plan can't take more than this in one go
FORBIDDEN = (".ssh", ".aws", ".gnupg", "Library", ".claude", "Buddy", ".config", ".Trash", ".cache")
SEARCH_IN = ("", "github", "Documents", "Projects", "Developer", "Code", "dev", "Desktop")


def clean(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower().replace("-", " ").replace("_", " ")).strip()


class Projects:
    def __init__(self, settings, home: Path | None = None):
        self.settings = settings
        self.home = (home or Path.home()).resolve()

    def all(self) -> dict[str, str]:
        out = {"buddy test": str(default_root())}
        out.update({clean(k): v for k, v in (self.settings["projects"] or {}).items()})
        return out

    def resolve(self, name: str) -> tuple[str, Path] | None:
        want = clean(name)
        if not want:
            return None
        items = self.all()
        for k, v in items.items():
            if k == want:
                return k, Path(v)
        hits = [(k, v) for k, v in items.items() if want in k or k in want]
        return (hits[0][0], Path(hits[0][1])) if len(hits) == 1 else None

    def check_path(self, path: Path) -> Path:
        """The folder, or ValueError saying why not. Never the home folder, never anywhere secrets or Buddy live."""
        p = path.expanduser().resolve()
        if not p.is_dir():
            raise ValueError("that folder isn't there")
        if p == self.home or self.home not in p.parents:
            raise ValueError("projects have to be a folder inside your home folder, not the home folder itself")
        for f in FORBIDDEN:
            bad = self.home / f
            if p == bad or bad in p.parents or p in bad.parents:
                raise ValueError("I won't work in a folder that holds keys, settings or my own data")
        return p

    def locate(self, name: str) -> list[Path]:
        """Folders that look like what they said (by name), a few places down from home."""
        want = clean(name)
        found: list[Path] = []
        if not want:
            return found
        for where in SEARCH_IN:
            base = self.home / where if where else self.home
            try:
                for d in sorted(base.iterdir()):
                    if d.is_dir() and not d.name.startswith(".") and clean(d.name) == want and d not in found:
                        try:
                            self.check_path(d)
                            found.append(d)
                        except ValueError:
                            pass
            except OSError:
                continue
        return found

    def add(self, name: str, path: Path) -> str:
        p = self.check_path(path)
        n = clean(name) or clean(p.name)
        if n in ("buddy test",):
            raise ValueError("that name is taken")
        cur = dict(self.settings["projects"] or {})
        if len(cur) >= 12:
            raise ValueError("that's plenty of projects; forget one first")
        cur[n] = str(p)
        self.settings.update({"projects": cur})
        return n

    def remove(self, name: str) -> str | None:
        r = self.resolve(name)
        cur = dict(self.settings["projects"] or {})
        if r is None or r[0] not in {clean(k) for k in cur}:
            return None
        for k in list(cur):
            if clean(k) == r[0]:
                del cur[k]
        self.settings.update({"projects": cur})
        return r[0]

    def list_text(self) -> str:
        items = self.all()
        return "Projects I can work in: " + ", ".join(items) + "."


# ---------- BUDDY.MD ----------
def notes_path(root: Path) -> Path | None:
    for n in NOTES_NAMES:
        if (root / n).is_file():
            return root / n
    return None


def notes(root: Path) -> str:
    p = notes_path(root)
    if p is None:
        return ""
    try:
        return p.read_text()[:MAX_NOTES].strip()
    except OSError:
        return ""


def add_note(root: Path, line: str) -> str:
    line = " ".join(str(line).split())[:300]
    if not line:
        raise ValueError("say what to write")
    p = notes_path(root) or root / "BUDDY.MD"
    existing = p.read_text() if p.exists() else "# Rules for Buddy in this project\n"
    if len(existing) > 20_000:
        raise ValueError("BUDDY.MD is getting long; tidy it up first")
    with p.open("a") as f:
        f.write(("" if existing.endswith("\n") else "\n") + f"- {line}\n")
    return p.name


# ---------- size ----------
def gather(root: Path, only: list[str] | None = None) -> tuple[list[str], int]:
    """The source files (relative names) and their total size in characters. Secrets and generated folders skipped."""
    files: list[str] = []
    total = 0
    root = root.resolve()
    pool = [root / o for o in only] if only else [root]
    for base in pool:
        paths = [base] if base.is_file() else sorted(base.rglob("*")) if base.exists() else []
        for f in paths:
            try:
                rel = f.resolve().relative_to(root)
            except ValueError:
                continue
            if any(part in SKIP_DIRS or part.startswith(".") and part not in (".",) for part in rel.parts[:-1]):
                continue
            if not f.is_file() or f.suffix.lower() not in SOURCE_EXT or SENSITIVE.search(str(rel)):
                continue
            try:
                n = f.stat().st_size
            except OSError:
                continue
            if n > FILE_CAP:
                continue
            files.append(str(rel))
            total += n
    return files, total


def size_up(chars: int) -> str:
    return "small" if chars <= SMALL_CHARS else "big" if chars <= BIG_CHARS else "toobig"


def words(chars: int) -> str:
    k = round(chars / 5 / 1000)
    return f"about {max(k, 1)} thousand words of code"


def pick_model(text: str) -> str | None:
    t = (text or "").lower()
    if re.search(r"\b(sonnet|claude|bigger claude|smart|best|biggest)\b", t):
        return "sonnet"
    if re.search(r"\b(groq|gpt|open ?source|free)\b", t):
        return "groq"
    if re.search(r"\b(haiku|cheap|cheaper|stay|keep|small|same|fast)\b", t):
        return "haiku"
    return None


REVIEW_SYSTEM = (
    "You are reviewing code for its owner, who hears your answer spoken aloud. Say what is wrong or risky first, most "
    "serious first, naming the file and the fix; then one idea worth adding. Only report what you can actually see in "
    "the code given: never guess about files you were not shown. If it looks sound, say so plainly. Plain speech, no "
    "markdown, no lists, at most {words} words.")


async def run_model_step(step: dict, root: Path, *, llm, groq, settings) -> str:
    """Run one review/ideas step with the model chosen for it: haiku (medium effort), sonnet, or the bigger Groq model."""
    root = root.resolve()
    parts, total = [], 0
    for rel in step.get("attach") or []:
        try:
            f = (root / rel).resolve()
            f.relative_to(root)
            if SENSITIVE.search(rel) or not f.is_file() or f.stat().st_size > FILE_CAP:
                continue
            text = f.read_text(errors="replace")
        except (OSError, ValueError):
            continue
        parts.append(f"=== {rel} ===\n{text}")
        total += len(text)
    if not parts:
        raise LLMError("I couldn't read any of the files")
    rules = notes(root)
    system = REVIEW_SYSTEM.format(words=int(step.get("words") or 150))
    if rules:
        system += "\n\nThe owner's rules for this project (BUDDY.MD):\n" + rules
    prompt = (step["think"] or "Review this code.") + "\n\n" + "\n\n".join(parts)
    model = step.get("model") or "haiku"
    if model == "groq":
        if groq is None or not groq.ready():
            raise LLMError("Groq isn't available right now; ask again and pick Sonnet")
        if total > GROQ_CHARS:
            raise LLMError("that's more than Groq's free plan takes in one go; ask again and pick Sonnet")
        return await groq.small(system, prompt, max_tokens=700, model="openai/gpt-oss-120b", effort="medium")
    res = await llm.chat([{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                         tier="smart" if model == "sonnet" else "fast", max_tokens=900,
                         effort="medium", kind="review")
    return (res.content or "").strip()
