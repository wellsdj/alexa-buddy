"""Check yourself, and the morning / evening rundown: answered from data Buddy already has, so they cost no tokens."""
from __future__ import annotations

from .. import intents
from .base import Reply


class MomentsSkill:
    TOOLS: list = []   # answered by quick rules only, no tool for Claude
    async def intent_health(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        fn = getattr(self, "health_fn", None)
        if fn is None:
            return None
        try:
            return Reply(await fn(), intent="health")
        except Exception:  # noqa: BLE001 - a broken check must not break a conversation
            return Reply("I couldn't check just now.", intent="health")

    async def intent_moment(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        fn = getattr(self, "moment_fn", None)
        if fn is None:
            return None
        try:
            said = await fn(it.args.get("kind") or "morning")
        except Exception:  # noqa: BLE001
            said = ""
        return Reply(said or "Nothing much on today. Weather, alarms and homework are all quiet.", intent="moment")
