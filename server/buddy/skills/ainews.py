"""Anything new in AI? Answered from the daily look in buddy/ainews.py: no Claude call, no tokens."""
from __future__ import annotations

from .. import intents
from .base import Reply


class AiNewsSkill:
    TOOLS: list = []  # a quick command only: nothing for Claude to choose

    async def intent_ai_news(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        news = getattr(self, "ainews", None)
        if news is None:
            return None
        try:
            return Reply(await news.spoken(), intent="ai_news")
        except Exception:  # noqa: BLE001 - a dead feed must never break a conversation
            return Reply("I couldn't look just now. I'll try again later.", intent="ai_news")
