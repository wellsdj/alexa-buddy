"""Plan A (Buddy 2): "quiet mode", "normal mode", "not you" and "why did you answer that?". The rules themselves are in
buddy/wakeguard.py; the hub owns the Guard and the wake log and hands them to the brain."""
from __future__ import annotations

import time
from datetime import datetime

from .. import intents, wakeguard
from .base import Reply


class WakesSkill:
    TOOLS: list = []   # quick rules only, no tool for Claude

    def _guard(self):
        return getattr(self, "guard", None)

    async def intent_quiet_mode(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        g = self._guard()
        if g is None:
            return None
        minutes = it.args.get("minutes")
        if minutes is None:  # "for the evening": until 11pm (at least an hour)
            now = datetime.fromtimestamp(time.time())
            end = now.replace(hour=23, minute=0, second=0, microsecond=0)
            minutes = max(60, int((end - now).total_seconds() // 60))
        g.quiet_mode(minutes, "you asked me to keep quiet while you talk")
        span = (f"for {minutes} minutes" if minutes < 60 else "for an hour" if minutes == 60 else
                f"for {minutes // 60} hours" if minutes % 60 == 0 else f"for about {round(minutes / 60)} hours")
        return Reply(f"Okay, quiet mode {span}. I'll only wake for a clear \"hey buddy\". Say \"normal mode\" to end it.",
                     intent="quiet_mode", follow_up=False)

    async def intent_quiet_end(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        g = self._guard()
        if g is None:
            return None
        was = g.end_quiet()
        return Reply("Back to normal listening." if was else "I'm already listening normally.", intent="quiet_end")

    async def intent_quiet_status(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        g = self._guard()
        return Reply(g.status_text(), intent="quiet_status") if g is not None else None

    async def intent_not_for_you(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        g, log = self._guard(), getattr(self, "wakes", None)
        if g is None:
            return None
        n = g.strike("told it wasn't for me")
        if log is not None:
            last = log.last_answered()
            if last:
                log.update(last["id"], label="not_for_buddy", told=True)
        conv.pending = None
        return Reply("Sorry, I'll keep out of it." if n == 1 else "Sorry. I'll be extra careful for a while.",
                     intent="not_for_you", follow_up=False)

    async def intent_wake_why(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        log = getattr(self, "wakes", None)
        if log is None:
            return None
        return Reply(wakeguard.why_text(log.last_answered()), intent="wake_why")
