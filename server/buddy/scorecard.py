"""Plan S phase 5: how we'll know it worked. This week against last week, from the chats and timings on this Mac:
how often you had to ask again or correct Buddy, how fast it answered, and how many turns you marked 👎."""
from __future__ import annotations

import json
import re
import statistics
import time
from pathlib import Path

DAY = 86400
STAGES = ("wait", "ears", "think", "haiku", "check", "reword", "search", "voice", "hold")  # (timing.py's steps of a turn)
STAGE_WORDS = {"wait": "waiting for you to finish", "ears": "understanding your words", "think": "working out what to do",
               "haiku": "Claude", "check": "the fact-check", "reword": "rewording", "search": "searching the web",
               "voice": "starting the voice", "hold": "getting the sound out"}


def slow_problem(data_dir: Path, now: float | None = None) -> str:
    """"" when answers are fine; else one sentence saying they've been slow and where the time goes (for the 3am check)."""
    w = window(Path(data_dir), (time.time() if now is None else now) - DAY, (time.time() if now is None else now) + 1)
    if w["speed_turns"] >= 8 and w["median_ms"] and w["median_ms"] > 3000:
        where = STAGE_WORDS.get(w["slowest_stage"], "somewhere")
        return f"my answers were slow yesterday (about {w['median_ms'] / 1000:.1f} seconds in the middle), mostly {where}"
    return ""
AGAIN = re.compile(r"\b(say that again|say it again|repeat that|pardon|what did you say|was that for me|come again|"
                   r"i didn'?t (hear|catch) that|sorry,? what)\b", re.I)
CORRECTION = re.compile(r"^\W*(no|nope|actually|i (said|meant|wanted)|that'?s (wrong|not)|not that|wrong)\b", re.I)


def _rows(path: Path, since: float) -> list[dict]:
    out = []
    try:
        for line in path.read_text().splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("t", 0) >= since:
                out.append(r)
    except OSError:
        pass
    return out


def window(data_dir: Path, start: float, end: float) -> dict:
    chats = [r for r in _rows(data_dir / "chats.jsonl", start) if r["t"] < end and r.get("role") == "user"]
    times = [r for r in _rows(data_dir / "timings.jsonl", start) if r["t"] < end and r.get("total")]
    turns = [r for r in _rows(data_dir / "turns.jsonl", start) if r["t"] < end]
    totals = sorted(r["total"] for r in times)
    n = len(chats)
    corrections = sum(1 for r in chats if CORRECTION.search(r.get("content", "")))
    again = sum(1 for r in chats if AGAIN.search(r.get("content", "")))
    stage_medians = {k: int(statistics.median(v)) for k in STAGES if (v := [r[k] for r in times if r.get(k) is not None])}
    slowest = max(stage_medians, key=stage_medians.get) if stage_medians else None
    return {"stage_medians_ms": stage_medians, "slowest_stage": slowest, "lines": n, "again": again, "corrections": corrections,
            "one_correction_in": round(n / corrections) if corrections else None,
            "speed_turns": len(totals),
            "median_ms": int(statistics.median(totals)) if totals else None,
            "under_1500": round(sum(t < 1500 for t in totals) / len(totals), 2) if totals else None,
            "under_2500": round(sum(t < 2500 for t in totals) / len(totals), 2) if totals else None,
            "thumbs_down": sum(1 for r in turns if r.get("thumbs") == "down"),
            "turns_kept": len(turns)}


def card(data_dir: Path, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    return {"this_week": window(Path(data_dir), now - 7 * DAY, now + 1),
            "last_week": window(Path(data_dir), now - 14 * DAY, now - 7 * DAY),
            "targets": {"again_per_week": 5, "one_correction_in": 40, "under_1500": 0.5, "under_2500": 0.9}}
