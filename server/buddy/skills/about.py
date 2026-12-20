"""Buddy knowing about itself: which model answered, what it's made of, what it costs, and choosing the model.

The facts and the choice live in selfknow.py; this is how Claude and the quick commands reach them.
"""
from __future__ import annotations

import time

from .. import intents, selfknow
from .base import Reply


class AboutSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "about_me", "description": "Facts about yourself, to answer questions about you from what's "
            "true, never guessed: which model answered each of your last answers and why, which models do which jobs "
            "(Haiku, Sonnet, Groq, hearing), which voice you are speaking in right now (ElevenLabs or the free one, and why), what you're made of (the Mac, the desk unit), what you've "
            "cost, how you're doing, and everything you can do. Use it for any question about yourself.",
            "parameters": {"type": "object", "properties": {
                "topic": {"type": "string", "enum": ["all", "models", "voice", "last_answer", "costs", "hardware",
                                                     "health", "abilities", "settings"]}}}}},
        {"type": "function", "function": {
            "name": "choose_model", "description": "Choose which Claude model answers, when they ask for one "
            "(\"use Sonnet for this\", \"always use Sonnet\", \"back to Haiku\"). scope: this_answer (from your next "
            "step on, this answer is written by that model: call it FIRST, then answer), this_chat (until the chat "
            "ends), always (the everyday model from now on), normal (undo any choice). Only haiku and sonnet can "
            "answer; asking for opus or groq gets told why not.",
            "parameters": {"type": "object", "properties": {
                "model": {"type": "string", "enum": ["haiku", "sonnet", "opus", "groq"]},
                "scope": {"type": "string", "enum": ["this_answer", "this_chat", "always", "normal"]}},
                "required": ["model", "scope"]}}},
    ]

    async def tool_about_me(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        return selfknow.fact_sheet(self, conv, str(a.get("topic") or "all")), "", []

    async def tool_choose_model(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        key = str(a.get("model") or "").lower()
        scope = str(a.get("scope") or "this_answer")
        if scope == "normal":
            return selfknow.set_choice(conv, self.settings, "haiku", "reset"), "", []
        refusal = selfknow.refuse(key)
        if refusal:
            return f"Not changed. Tell them: {refusal}", "", []
        if scope == "this_answer":
            ctx["model"] = selfknow.ANSWER_MODELS[key]
            ctx["model_asked"] = True
            return (f"Done: from your next step on you are {selfknow.spoken_name(ctx['model'])}. Now answer what "
                    "they asked (don't mention the switch unless they asked about it)."), "", []
        said = selfknow.set_choice(conv, self.settings, key, "always" if scope == "always" else "chat")
        if scope == "this_chat":
            ctx["model"] = selfknow.ANSWER_MODELS[key]
            ctx["model_chosen"] = True
        return f"Done. Tell them in your words: {said}", "", []

    # ---------- quick commands: answered from the record, no model needed ----------
    async def intent_model_last(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        return Reply(selfknow.explain_last(conv, self.settings), intent="model_last")

    async def intent_model_setup(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        return Reply(selfknow.explain_setup(conv, self.settings), intent="model_setup")

    async def intent_model_choose(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        key, scope = it.args.get("model", ""), it.args.get("scope", "chat")
        if scope == "reset":
            return Reply(selfknow.set_choice(conv, self.settings, "haiku", "reset"), intent="model_choose")
        refusal = selfknow.refuse(key)
        if refusal:
            return Reply(refusal, intent="model_choose")
        if scope != "once":
            return Reply(selfknow.set_choice(conv, self.settings, key, scope), intent="model_choose")
        # "Use Sonnet for that": the last question, answered again by that model.
        question = next((m["content"] for m in reversed(conv.history) if m["role"] == "user"), "")
        if not question:
            conv.model_choice = {"model": selfknow.ANSWER_MODELS[key], "t": time.time()}
            return Reply(f"Okay, I'll use {selfknow.spoken_name(selfknow.ANSWER_MODELS[key])}. What would you "
                         "like to ask?", intent="model_choose", follow_up=True)
        ctx["model"] = selfknow.ANSWER_MODELS[key]
        ctx["model_asked"] = True
        ctx["redo"] = question
        return await self._llm(question, conv, ctx, tier="smart" if key == "sonnet" else "fast", allow_think=False)
