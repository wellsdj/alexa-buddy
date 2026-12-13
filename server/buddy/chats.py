"""Every chat, kept on the Mac (data/chats.jsonl), so Buddy can go back to one. Only the lines that went into the
conversation are here (never spelled-out passwords)."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from pathlib import Path

from .memory import content_words

NEW_CHAT_AFTER_S = 30 * 60
MAX_BYTES = 20_000_000


def add(path: Path, role: str, content: str, speaker: str = "", t: float | None = None) -> None:
    row = {"t": t or time.time(), "role": role, "content": content, **({"speaker": speaker} if speaker else {})}
    try:
        if path.exists() and path.stat().st_size > MAX_BYTES:
            path.write_text("\n".join(path.read_text().splitlines()[-50_000:]) + "\n")
        with path.open("a") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass


def _chats(path: Path) -> list[list[dict]]:
    out: list[list[dict]] = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not out or row["t"] - out[-1][-1]["t"] > NEW_CHAT_AFTER_S:
            out.append([])
        out[-1].append(row)
    return out


def _line(row: dict) -> str:
    who = "Buddy" if row["role"] == "assistant" else (row.get("speaker") or "Them")
    return f"{who}: {row['content'][:240]}"


def search(path: Path, query: str = "", day: str = "", now: datetime | None = None) -> str:
    """The chats that best match, with the lines around what matched. No query: the latest few."""
    now = now or datetime.now()
    day = (day or "").strip().lower()
    wanted = {"today": now.date(), "yesterday": now.date() - timedelta(days=1)}.get(day)
    if not wanted and day:
        try:
            wanted = datetime.fromisoformat(day).date()
        except ValueError:
            pass
    words = content_words(query or "")
    found = []
    for chat in _chats(path):
        if wanted and datetime.fromtimestamp(chat[0]["t"]).date() != wanted:
            continue
        hits = [i for i, row in enumerate(chat) if words & content_words(row["content"])]
        score = len(words & set().union(*(content_words(r["content"]) for r in chat)))
        if words and not score:
            continue
        found.append((score, chat[0]["t"], chat, hits))
    if not found:
        return "No chat about that is saved."
    out = []
    for _, t, chat, hits in sorted(found, key=lambda x: (x[0], x[1]), reverse=True)[:3]:
        keep = sorted({j for i in hits for j in (i - 1, i, i + 1) if 0 <= j < len(chat)}) or range(min(len(chat), 6))
        out.append(f"Chat on {datetime.fromtimestamp(t).strftime('%A %-d %B at %H:%M')}:\n"
                   + "\n".join(_line(chat[j]) for j in list(keep)[:12]))
    return "\n\n".join(out)
