"""Skills (1.1): saved know-how, one plain file each: data/skills/<name>/SKILL.md.

A skill is guidance Claude follows ("how to do a bedtime story the way they like it"). It never holds power of its
own: anything it asks for still goes through the same tools and the same safety rules, so a taught skill can't
grant itself more than Buddy already has.

Only the names are in the prompt (a line, about 60 tokens). The full text is read only when a skill is used.
Taught skills start as `draft`; after one good run they're `trusted`. Every change keeps a backup first, so a
forgotten skill can be brought back. data/skills is private (never committed to the public repo).
"""
from __future__ import annotations

import difflib
import re
import shutil
import time
from pathlib import Path

MAX_BODY = 1500
MAX_NAME = 40

STARTER = {
    "bedtime story": ("A calm, short bedtime story",
                      "Tell a gentle story of about 150 words, spoken aloud, with a cosy ending and no scary parts. "
                      "Ask what it should be about only if they haven't said. Finish with 'night night'."),
    "quiz me": ("A quick quiz, one question at a time",
                "Ask one question at a time on the subject they name (or revision they have coming up). Wait for the "
                "answer, say if it's right in a few words, then the next. Stop after five or when they say."),
    "explain like i'm 10": ("Explain anything simply",
                            "Explain the thing they name in plain words a ten-year-old would follow: two or three short "
                            "sentences and one everyday comparison. No jargon. Offer to go deeper."),
    "decide for me": ("Make a quick choice for them",
                      "When they can't choose between options, pick one at once and give one short reason. Don't ask "
                      "questions back. If they only gave one option, suggest a second to compare."),
    "plan my evening": ("A simple evening shape",
                        "Using what you know (homework due, alarms, the weather), suggest a realistic order for the "
                        "evening in three or four short spoken steps, including some time to relax."),
    "breathing break": ("A short calming breathing exercise",
                        "Guide five slow breaths: say 'in' for four, 'hold' for two, 'out' for six, with the counts in "
                        "words, one breath per sentence. Keep your voice calm and brief."),
    "random fact": ("One surprising fact",
                    "Tell one true, surprising fact in two sentences. If they name a topic, pick it from there. Don't "
                    "repeat one you've told them before in this chat."),
    "flashcards": ("Flashcard practice from their homework or notes",
                   "Use what you know of their homework and notes to ask short flashcard-style questions, one at a "
                   "time, the answer after they've tried. Keep score out loud every five."),
    "trivia": ("A trivia round",
               "Ask four trivia questions, one at a time, easy to hard, on a topic they choose (or mixed). Give the "
               "score at the end with a bit of banter."),
    "dice and coins": ("Roll a die or flip a coin",
                       "When asked, pick a random result (a die is 1 to 6, a coin is heads or tails) and say it "
                       "with a tiny bit of drama. Never favour a result."),
}


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower().replace("'", "")).strip("-")[:MAX_NAME]


def clean_name(name: str) -> str:
    n = re.sub(r"^(the|a|an)\s+", "", re.sub(r"\s+", " ", (name or "").strip(" .?!\"'")).lower())
    return re.sub(r"\s+skill$", "", n).strip()[:MAX_NAME]


class Skillbook:
    def __init__(self, data_dir):
        self.dir = Path(data_dir) / "skills"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._seed()

    def _seed(self) -> None:
        """The starter pack, once. Skills they delete stay deleted."""
        flag = self.dir / ".seeded"
        if flag.exists():
            return
        for name, (desc, body) in STARTER.items():
            if not (self.dir / slug(name) / "SKILL.md").exists():
                self._write(name, desc, body, taught_by="starter", status="trusted")
        flag.write_text("1")

    # ---------- files ----------
    def _write(self, name: str, desc: str, body: str, taught_by: str, status: str, uses: int = 0) -> None:
        d = self.dir / slug(name)
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc.strip()[:120]}\nstatus: {status}\n"
                                    f"taught_by: {taught_by}\nuses: {uses}\n---\n{body.strip()[:MAX_BODY]}\n")

    def _read(self, path: Path) -> dict | None:
        try:
            raw = path.read_text()
        except OSError:
            return None
        m = re.match(r"---\n(.*?)\n---\n(.*)", raw, re.S)
        if not m:
            return None
        meta = dict(line.split(": ", 1) for line in m.group(1).splitlines() if ": " in line)
        meta["body"] = m.group(2).strip()
        meta["uses"] = int(meta.get("uses") or 0)
        return meta

    def all(self) -> list[dict]:
        out = [self._read(p) for p in sorted(self.dir.glob("*/SKILL.md"))]
        return [s for s in out if s and s.get("name")]

    def names(self) -> list[str]:
        return [s["name"] for s in self.all()]

    # ---------- finding ----------
    def find(self, name: str) -> dict | None:
        """Exact, then close (a mis-heard name), then a name that contains what was said."""
        want = clean_name(name)
        if not want:
            return None
        skills = self.all()
        for s in skills:
            if clean_name(s["name"]) == want:
                return s
        close = difflib.get_close_matches(want, [clean_name(s["name"]) for s in skills], n=1, cutoff=0.78)
        if close:
            return next(s for s in skills if clean_name(s["name"]) == close[0])
        part = [s for s in skills if len(want) >= 4 and (want in clean_name(s["name"]) or clean_name(s["name"]) in want)]
        return part[0] if len(part) == 1 else None

    def mentioned(self, request: str) -> bool:
        """Does the request point at a skill (the word, teaching, or one of the names)? Only then is the tool shown."""
        t = (request or "").lower()
        if re.search(r"\b(skills?|teach|learn|routine)\b", t):
            return True
        return any(clean_name(n) in t for n in self.names())

    def catalog_line(self) -> str:
        names = self.names()
        return ("Skills you know (use the skill tool to run one, or to teach, change or forget one): "
                + ", ".join(names) + ".") if names else ""

    # ---------- changing (a backup first, always) ----------
    def _backup(self, name: str) -> None:
        src = self.dir / slug(name)
        if src.exists():
            dest = self.dir / ".backup" / f"{slug(name)}-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**9:09d}"
            dest.parent.mkdir(exist_ok=True)
            shutil.copytree(src, dest)

    def teach(self, name: str, description: str, body: str, taught_by: str = "you") -> dict:
        name = clean_name(name)
        if not name or not body.strip():
            raise ValueError("a skill needs a name and what to do")
        self._backup(name)
        old = self.find(name)
        self._write(name, description or body[:80], body, taught_by, "draft", uses=0 if not old else old["uses"])
        return self.find(name)

    def forget(self, name: str) -> str | None:
        s = self.find(name)
        if not s:
            return None
        self._backup(s["name"])
        shutil.rmtree(self.dir / slug(s["name"]), ignore_errors=True)
        return s["name"]

    def restore(self, name: str) -> bool:
        backups = sorted((self.dir / ".backup").glob(f"{slug(name)}-*")) if (self.dir / ".backup").exists() else []
        if not backups:
            return False
        shutil.copytree(backups[-1], self.dir / slug(name), dirs_exist_ok=True)
        return True

    def used(self, name: str) -> dict | None:
        """Called when a skill is run. A taught skill that has run once is trusted."""
        s = self.find(name)
        if not s:
            return None
        self._write(s["name"], s["description"], s["body"], s.get("taught_by", ""), "trusted", s["uses"] + 1)
        return self.find(s["name"])

    def list_text(self) -> str:
        names = self.names()
        if not names:
            return "I don't know any skills yet. Teach me one: say do the skill of, and a name."
        return f"I know {len(names)} skills: " + ", ".join(names) + "."
