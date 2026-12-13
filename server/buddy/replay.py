"""The safety net: does Buddy still treat the things you've really said the same way?

Every timed turn keeps what was heard (data/timings.jsonl). This plays those lines back through the part of Buddy that
decides what to do with them, and compares with the last approved run: "this used to set an alarm, now it goes to
Claude". Run it before and after changing anything in the middle of Buddy:

    python -m buddy.replay           # what changed since the approved run
    python -m buddy.replay --save    # approve how it is now

Nothing is sent, played, said, saved or looked up: Claude, the weather and the voice are stand-ins, and it works in a
throwaway folder. The lines and the approved run stay in data/ on this Mac and never go in the repo.
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .alarms import AlarmStore
from .brain import Brain, Conversation
from .claude import ClaudeResult
from .config import DATA_DIR, Settings
from .memory import MemoryManager, MemoryStore

MOMENT = datetime(2026, 12, 8, 16, 30, tzinfo=ZoneInfo("Europe/London"))  # always "now", so runs can be compared


class _NoClaude:
    """Stands in for Claude: answers at once, and never uses a tool."""

    def ready(self) -> bool:
        return True

    async def chat(self, messages, *, on_text=None, **kw):
        if on_text:
            on_text("Okay.")
        return ClaudeResult(content="Okay.", tool_calls=[], model="stand-in")


class _NoWeather:
    def __getattr__(self, name):
        async def answer(*a, **kw):
            return "It's ten degrees and dry."
        return answer


async def route(text: str, folder: Path) -> str:
    """What Buddy does with this line, in a few words: "alarm", "volume [volume]", "llm" (goes to Claude)..."""
    settings = Settings(folder)
    settings.update({"reword_replies": False, "fact_check": False})
    memory = MemoryStore(folder / "memory.json")
    claude = _NoClaude()
    brain = Brain(settings, claude, AlarmStore(folder / "alarms.json"), memory,
                  MemoryManager(memory, claude, settings), _NoWeather())
    brain.now = lambda: MOMENT
    reply = await brain.handle(text, Conversation())
    does = sorted({str(a.get("type")) for a in reply.actions})
    return reply.intent + (f" [{', '.join(does)}]" if does else "")


def lines(data_dir: Path) -> list[str]:
    """The different things you've said, oldest first."""
    path = data_dir / "timings.jsonl"
    seen: dict[str, None] = {}
    for row in path.read_text().splitlines() if path.exists() else []:
        try:
            text = str(json.loads(row).get("text") or "").strip()
        except json.JSONDecodeError:
            continue
        if text:
            seen.setdefault(text)
    return list(seen)


async def run(said: list[str]) -> dict[str, str]:
    out = {}
    for text in said:
        with tempfile.TemporaryDirectory() as folder:
            try:
                out[text] = await route(text, Path(folder))
            except Exception as e:  # noqa: BLE001 - a crash is a result too: the one we most want to see
                out[text] = f"CRASHED: {type(e).__name__}: {e}"
    return out


def compare(before: dict[str, str], now: dict[str, str]) -> list[str]:
    return [f'"{t}": was {before[t]}, now {now[t]}' for t in now if t in before and before[t] != now[t]]


def main(argv: list[str], data_dir: Path = DATA_DIR) -> int:
    approved = data_dir / "replay.json"
    now = asyncio.run(run(lines(data_dir)))
    if not now:
        print("Nothing to replay yet: talk to Buddy first.")
        return 0
    crashed = [f'"{t}": {r}' for t, r in now.items() if r.startswith("CRASHED")]
    if "--save" in argv or not approved.exists():
        approved.write_text(json.dumps(now, indent=1, ensure_ascii=False))
        print(f"Saved how Buddy handles {len(now)} real lines.")
        print("\n".join(crashed))
        return 1 if crashed else 0
    changed = compare(json.loads(approved.read_text()), now)
    print(f"{len(now)} real lines, {len(changed)} handled differently, {len(crashed)} crashed.")
    print("\n".join(changed + crashed))
    return 1 if changed or crashed else 0


if __name__ == "__main__":
    import logging
    logging.disable(logging.CRITICAL)
    sys.exit(main(sys.argv[1:]))
