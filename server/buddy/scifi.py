"""Sci-fi mode (off until they switch it on; it stays how they left it): long jobs done in the background, and
speaking up by itself when something matters. Everything it says goes through hub.announce, so it never talks
over anything. skills/scifi.py is what they can ask for."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta

from .llm import LLMError

log = logging.getLogger("buddy.scifi")

MAX_JOBS = 2
JOB_LIMIT_S = 180
RAIN_CHANCE = 60  # percent in the next hour before it's worth a mention
SEARCH_TOOL = {"type": "function", "function": {
    "name": "web_search", "description": "Search the web for current or factual information.",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}}
JOB_PROMPT = """You are {name}, a voice assistant, finishing a job your user asked for while they got on with
something else. Today is {today}; home is {place}. Do the job properly (search the web if it needs current facts),
then report back in plain spoken English: no lists, markdown or links, under {words} words, most useful thing
first. You can't do anything except search and write: never say you booked, sent or changed something.
What you know about them:
{memories}"""


class Jobs:
    """Thinking or looking things up that takes a while. The answer is said when it's ready."""

    def __init__(self, brain):
        self.brain = brain
        self.running: dict[asyncio.Task, str] = {}

    def start(self, title: str, task: str, words: int = 110, ask: str = "") -> bool:
        if len(self.running) >= MAX_JOBS or self.brain.say_later is None:
            return False
        t = asyncio.create_task(self._run(title, task, words, ask))
        self.running[t] = title
        t.add_done_callback(lambda x: self.running.pop(x, None))
        return True

    def status(self) -> str:
        if not self.running:
            return "Nothing's on the go."
        return "Still working on " + " and ".join(self.running.values()) + "."

    def stop(self) -> str:
        n = len(self.running)
        for t in list(self.running):
            t.cancel()
        return "Stopped." if n else "There's nothing to stop."

    async def _run(self, title: str, task: str, words: int, ask: str) -> None:
        try:
            text = await asyncio.wait_for(self._think(task, words), timeout=JOB_LIMIT_S)
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, LLMError) as e:
            log.warning("background job failed: %s", e)
            text = ""
        except Exception:  # noqa: BLE001 - say so rather than vanish
            log.exception("background job failed")
            text = ""
        if not text:
            await self.brain.say_later(f"Sorry, I couldn't finish {title}. Ask me again?", False)
            return
        await self.brain.say_later(f"I've done {title}. {text}" + (f" {ask}" if ask else ""), bool(ask))

    async def _think(self, task: str, words: int) -> str:
        b = self.brain
        messages = [{"role": "system", "content": JOB_PROMPT.format(
            name=b.settings["assistant_name"], today=b.now().strftime("%A %d %B %Y, %H:%M"),
            place=b.settings["location_name"] or "not set", words=words,
            memories=b.memory.render_for_prompt())}, {"role": "user", "content": task}]
        for _ in range(5):
            res = await b.llm.chat(messages, tier="smart", tools=[SEARCH_TOOL], max_tokens=1500)
            if not res.tool_calls:
                return speakable(res.content or "")
            messages.append(res.assistant_message)
            for call in res.tool_calls:
                try:
                    query = json.loads(call["function"].get("arguments") or "{}").get("query", "")
                except json.JSONDecodeError:
                    query = ""
                found = await b.llm.web_search(query) if query else "no query"
                messages.append({"role": "tool", "tool_call_id": call.get("id", "web_search"), "content": found})
        return ""


def speakable(text: str) -> str:
    return " ".join(re.sub(r"[*#`_]|https?://\S+", "", text).split())


class Lookout:
    """Speaking up without being asked, only for things worth it, each at most once a day."""

    def __init__(self, hub):
        self.hub = hub
        self.path = hub.settings.data_dir / "scifi.json"

    def _said(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    async def tick(self, now: datetime | None = None) -> None:
        hub = self.hub
        if not hub.settings["sci_fi"] or not hub.awake:
            return
        now = now or hub.brain.now()
        if not 8 <= now.hour < 21:
            return
        targets = hub.devices() or [s for s in hub.sessions.values() if s.role == "ui"]
        if not targets:
            return
        said, today = self._said(), now.date().isoformat()
        for kind, find in (("rain", self.rain), ("tomorrow", self.tomorrow)):
            if said.get(kind) == today:
                continue
            text = await find(now)
            if not text:
                continue
            said[kind] = today
            self.path.write_text(json.dumps(said))
            hub.record("spoke_up", about=kind)
            hub._soon(hub.announce(targets[0], text, "(I mentioned this on my own: sci-fi mode)",
                                   awake_only=True, quiet_s=20, give_up_s=30 * 60))
            return  # one thing at a time

    async def rain(self, now: datetime) -> str:
        data = await self.hub.weather.fetch()
        if not data:
            return ""
        if ((data.get("current") or {}).get("precipitation") or 0) > 0.1:
            return ""  # already raining: they can see that
        later = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H")
        hourly = data.get("hourly") or {}
        for t, chance, mm in zip(hourly.get("time", []), hourly.get("precipitation_probability", []),
                                 hourly.get("precipitation", [])):
            if t.startswith(later) and (chance or 0) >= RAIN_CHANCE and (mm or 0) >= 0.2:
                at = (now + timedelta(hours=1)).hour % 12 or 12
                return f"Heads up, rain's likely from about {at} o'clock."
        return ""

    async def tomorrow(self, now: datetime) -> str:
        """In the evening: reminders and anything unusual about school tomorrow."""
        if now.hour < 19:
            return ""
        from .school_calendar import SchoolCalendar
        day = now.date() + timedelta(days=1)
        parts = []
        note = SchoolCalendar(self.hub.settings.data_dir).note(day)
        if note:
            parts.append(note)
        for ts, a in self.hub.alarms.upcoming(now.timestamp(), horizon_s=2 * 86400):
            when = self.hub.alarms.now_local(ts)
            if when.date() == day and a.kind == "reminder" and a.label:
                parts.append(f"You've got a reminder to {a.label} at {when:%H:%M}.")
        return ("About tomorrow. " + " ".join(parts[:4])) if parts else ""
