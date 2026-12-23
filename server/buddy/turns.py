"""Plan S phase 5: the black box. One row for every turn Buddy answered: what it heard (and how sure the ears were), who
spoke, which way it went and why, the model, the time each step took, what it said, and anything it quietly changed on the
way (a dictionary fix, a correction). The /turns page shows them. A thumbs-down on one files a note in your check-up with
everything needed to fix it, so you never have to describe what went wrong from memory.

Kept on this Mac in data/turns.jsonl (the last 14 days, at most MAX_ROWS turns). Never in the repo.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

MAX_ROWS = 1500
KEEP_S = 14 * 86400
SECRET = "(hidden)"


def explain(intent: str, model: str = "", tools: list[str] | None = None, searched: list | None = None) -> str:
    """Why it went the way it did, in plain words, from what the reply says about itself."""
    tools = tools or []
    if not intent:
        return "no reply"
    if intent in ("llm", "llm_deep"):
        used = f", using {', '.join(tools)}" if tools else ""
        web = f", after searching the web {len(searched)} time{'s' if len(searched) != 1 else ''}" if searched else ""
        return ("No built-in rule fitted, so Claude answered" + (" at length" if intent == "llm_deep" else "") + used + web + ".")
    if intent == "smalltalk":
        return "Small talk: the free Groq model answered in Buddy's voice."
    if intent in ("error", "llm_error"):
        return "Something failed on the way, so it said sorry."
    if intent == "empty":
        return "There was nothing to answer."
    if intent in ("off", "stop"):
        return "A stop or goodnight word: handled by a built-in rule."
    return f"A built-in rule ('{intent}') fitted, so no model was needed" + (f" (a model reworded it: {model})." if model else ".")


def _row_for_page(r: dict) -> dict:
    return r


class TurnBook:
    def __init__(self, path: Path, checkup=None):
        self.path = Path(path)
        self.checkup = checkup  # buddy.checkup.Checkup, to file a thumbs-down into
        self._lock = threading.Lock()
        self._rows: list[dict] = []
        self._load()

    # ---------- storage ----------
    def _load(self) -> None:
        try:
            lines = self.path.read_text().splitlines()
        except OSError:
            return
        cutoff = time.time() - KEEP_S
        for line in lines[-MAX_ROWS:]:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("t", 0) >= cutoff and r.get("id"):
                self._rows.append(r)

    def _save(self) -> None:
        try:
            self.path.write_text("".join(json.dumps(r, default=str) + "\n" for r in self._rows))
        except OSError:
            pass

    # ---------- writing ----------
    def add(self, *, session: str, heard: str, said: str, intent: str, model: str = "", conf: float | None = None,
            speaker: str = "", level_db: float | None = None, tools: list[str] | None = None, searched: list | None = None,
            notes: list[str] | None = None, hidden: bool = False, stt_ms: int | None = None, brain_ms: int | None = None,
            echo_db: float | None = None, sources: list[dict] | None = None, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        row = {"id": f"{int(now * 1000):x}{len(self._rows) % 256:02x}", "t": now, "session": session,
               "heard": SECRET if hidden else heard, "conf": None if conf is None else round(float(conf), 2),
               "speaker": speaker, "level_db": level_db, "echo_db": echo_db,
               "route": intent, "why": explain(intent, model, tools, searched), "model": model, "tools": tools or [],
               "searched": [q for q, _ in (searched or [])][:5] if searched and isinstance(searched[0], (list, tuple)) else [],
               "sources": sources or [],  # Google Maps pages the answer drew on
               "said": SECRET if hidden else said, "notes": notes or [],
               "steps": {"stt": stt_ms, "brain": brain_ms}, "thumbs": None}
        with self._lock:
            self._rows.append(row)
            if len(self._rows) > MAX_ROWS:
                self._rows = self._rows[-MAX_ROWS:]
            try:
                with self.path.open("a") as f:
                    f.write(json.dumps(row, default=str) + "\n")
            except OSError:
                pass
        return row

    def attach_steps(self, turn_id: str, timing_row: dict) -> None:
        """The timer's numbers for this turn, once they're known (after the first sound)."""
        keep = ("wait", "ears", "think", "haiku", "check", "reword", "search", "voice", "hold", "total", "haiku_calls",
                "haiku_tokens_in", "haiku_tokens_out", "early_transcript")
        with self._lock:
            r = self._find(turn_id)
            if r is not None:
                r["steps"] = {**r.get("steps", {}), **{k: timing_row[k] for k in keep if timing_row.get(k) is not None}}
                self._save()

    # ---------- reading ----------
    def _find(self, turn_id: str) -> dict | None:
        for r in reversed(self._rows):
            if r["id"] == turn_id:
                return r
        return None

    def get(self, turn_id: str) -> dict | None:
        with self._lock:
            r = self._find(turn_id)
            return dict(r) if r else None

    def recent(self, n: int = 50, only_down: bool = False) -> list[dict]:
        with self._lock:
            rows = [r for r in self._rows if not only_down or r.get("thumbs") == "down"]
            return [dict(r) for r in rows[-n:][::-1]]

    # ---------- the thumbs ----------
    def thumbs(self, turn_id: str, which: str, note: str = "") -> dict | None:
        """Mark a turn 👍 or 👎. A 👎 files one line in the check-up (once), with what's needed to fix it."""
        if which not in ("up", "down", ""):
            raise ValueError("thumbs must be up or down")
        with self._lock:
            r = self._find(turn_id)
            if r is None:
                return None
            first_down = which == "down" and r.get("thumbs") != "down"
            r["thumbs"] = which or None
            if note:
                r["note"] = note.strip()[:300]
            self._save()
            out = dict(r)
        if first_down and self.checkup is not None:
            self.checkup.add_note(self.fix_line(out))
        return out

    @staticmethod
    def fix_line(r: dict) -> str:
        """One check-up line with everything a fix needs: the words, the route, the reason, the numbers."""
        def q(s: str) -> str:
            return re.sub(r"\s+", " ", str(s)).strip().replace('"', "'")[:160]
        bits = [f"Turn {r['id']} went wrong: heard \"{q(r['heard'])}\""]
        if r.get("conf") is not None:
            bits.append(f"(ears {int(r['conf'] * 100)}% sure)")
        if r.get("speaker"):
            bits.append(f"from {q(r['speaker'])}")
        bits.append(f"-> {r['route']} ({q(r['why'])}) said \"{q(r['said'])}\"")
        if r.get("model"):
            bits.append(f"[{r['model']}]")
        st = r.get("steps") or {}
        if st.get("total"):
            bits.append(f"took {st['total']} ms")
        if r.get("notes"):
            bits.append("it also changed: " + q("; ".join(r["notes"])))
        if r.get("note"):
            bits.append(f"you said: {q(r['note'])}")
        bits.append("(see /turns)")
        return " ".join(bits)
