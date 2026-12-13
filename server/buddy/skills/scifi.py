"""Sci-fi mode: switching it, and what it adds (background jobs, planning a day, things on the Mac)."""
from __future__ import annotations

from .. import intents, mac
from ..scifi import Jobs
from .base import Reply

SCIFI_TOOLS = ("in_background", "plan_day", "mac")  # only offered while sci-fi mode is on
BUSY = "I've already got two things on the go. Try again when one's done."


class SciFiSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "in_background", "description": "For a job that takes a while (research, comparing things, "
            "working something out, writing something long): do it in the background so they can carry on, and tell "
            "them when it's ready. Also 'status' and 'stop' for those jobs. Booking or clicking through a website is "
            "go_online instead.",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["start", "status", "stop"]},
                "task": {"type": "string", "description": "everything they asked for, in full"},
                "title": {"type": "string", "description": "a few words, e.g. 'the revision plan'"}},
                "required": ["action"]}}},
        {"type": "function", "function": {
            "name": "plan_day", "description": "Plan or sort out a day for them (\"sort out my Saturday\"). Gathers "
            "the weather, reminders and school for that day and comes back with a plan shortly.",
            "parameters": {"type": "object", "properties": {
                "day": {"type": "string", "description": "today, tomorrow or a weekday"},
                "wishes": {"type": "string", "description": "anything they said they want in it"}},
                "required": ["day"]}}},
        {"type": "function", "function": {
            "name": "mac", "description": "Do something on their Mac, only when they ask: open a website (not apps), "
            "set the Mac's own volume (not yours), mute, turn the screen off, or check its battery or free space.",
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["open_website", "volume", "mute", "unmute",
                                                      "sleep_screen", "battery", "storage"]},
                "name": {"type": "string", "description": "the website's address"},
                "level": {"type": "integer", "description": "0-100"}},
                "required": ["action"]}}},
    ]

    @property
    def jobs(self) -> Jobs:
        if self._jobs is None:
            self._jobs = Jobs(self)
        return self._jobs

    async def intent_scifi(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        on = it.args.get("on")
        if on is None:
            return Reply(f"Sci-fi mode is {'on' if self.settings['sci_fi'] else 'off'}.", intent="scifi")
        self.settings.update({"sci_fi": on})
        if not on and self._jobs:
            self._jobs.stop()
        if not on and self.online:
            self.online.hush()
        return Reply(f"Sci-fi mode {'on' if on else 'off'}.", intent="scifi")

    async def tool_in_background(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        action = a.get("action", "start")
        if action in ("status", "stop"):
            said = self.jobs.status() if action == "status" else self.jobs.stop()
            return said, said, []
        task = str(a.get("task", "")).strip()
        if not task:
            return "error: say what the job is", "", []
        if not self.jobs.start(str(a.get("title") or "that job")[:60], task):
            return BUSY, "", []
        return "started", "On it. I'll tell you when it's ready.", []

    async def tool_plan_day(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        from ..school_calendar import SchoolCalendar
        from ..timetable import which_day
        now = self.now()
        day = which_day(str(a.get("day") or "today"), now)
        cal = SchoolCalendar(self.settings.data_dir)
        set_already = []
        for ts, al in self.alarms.upcoming(now.timestamp(), horizon_s=9 * 86400):
            when = self.alarms.now_local(ts)
            if when.date() == day and al.kind != "timer":
                set_already.append(f"{when:%H:%M} {al.label or al.kind}")
        facts = [f"Weather: {await self.weather.report('', day.isoformat())}",
                 "Already set: " + ("; ".join(set_already) or "nothing"),
                 "School: " + (cal.note(day) or ("a school day" if cal.is_school_day(day) else "no school"))]
        wishes = str(a.get("wishes") or "").strip()
        task = (f"Plan {day:%A %d %B} for them: a realistic shape for the morning, afternoon and evening, built "
                "round what's fixed, the weather and what you know they like.\n" + "\n".join(facts) +
                (f"\nThey want: {wishes}" if wishes else ""))
        if not self.jobs.start(f"your {day:%A} plan", task, words=120, ask="Want any reminders set for it?"):
            return BUSY, "", []
        return "started", f"Right, sorting out your {day:%A}. Give me a moment.", []

    async def tool_mac(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        level = a.get("level")
        done = await mac.do(str(a.get("action", "")), str(a.get("name") or ""),
                            int(level) if level is not None else None, runner=self.mac_runner)
        return done, done, []
