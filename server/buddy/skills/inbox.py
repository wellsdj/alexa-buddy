"""Quick answers about your inbox (read only): "any emails from Vinted?", "did Matthew email me?"."""
from __future__ import annotations

from .. import intents
from .base import Reply


class InboxSkill:
    TOOLS: list = []

    async def intent_inbox(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        fn = getattr(self, "inbox_fn", None)
        if fn is None:
            return None
        try:
            return Reply(await fn(it.args.get("who", "")), intent="inbox")
        except Exception:  # noqa: BLE001
            return Reply("I couldn't look at your inbox just now.", intent="inbox")
