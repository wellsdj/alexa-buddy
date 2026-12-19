"""The Buddy 2 opening, on request: "introduce v2". The hub plays the recording once this turn is over (hub.play_launch)."""
from __future__ import annotations

from .. import intents
from .base import Reply


class OpeningSkill:
    TOOLS: list = []   # quick rule only, no tool for Claude

    async def intent_introduce_v2(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        ready = getattr(self, "launch_ready_fn", None)
        if ready is None:
            return None
        if not ready():
            return Reply("I haven't got my opening recording on this Mac yet.", intent="introduce_v2_missing")
        return Reply("", intent="introduce_v2")  # said nothing here: the recording plays as soon as this turn is over
