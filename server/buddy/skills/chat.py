"""Stop, thanks, the time, and telling Claude to hush or think harder."""
from __future__ import annotations

import random

from .. import intents, spend, templates, version
from ..alarms import DAY_NAMES, ordinal, spoken_time
from .base import Reply


class ChatSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "go_quiet", "description": "The user wants you to stop, shut up, go away or turn off ENTIRELY "
                                               "(e.g. 'alright, that's me off to bed', 'leave it, I don't need you'). "
                                               "You go quiet straight away without saying anything.",
            "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {
            "name": "drop_topic", "description": "The user wants you to stop talking about ONE topic but carry on "
                                                 "otherwise (e.g. 'enough about the weather', 'stop going on about my "
                                                 "diet'). Remembered for the rest of the conversation.",
            "parameters": {"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]}}},
        {"type": "function", "function": {
            "name": "think_harder", "description": "Hand this to your smarter self: you say \"one sec\" and answer "
            "with a smarter model (a couple of seconds slower). Use it for anything that needs real thought: advice, "
            "feelings, planning, explaining something tricky, opinions, comparing options, maths, longer writing. Not "
            "for quick facts, chat or commands.",
            "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}}}},
    ]

    async def tool_think_harder(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        return "already using the larger model", "", []

    async def intent_off(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        n = it.name
        if not ctx.get("ringing"):
            self._music_off()  # "stop" over music means the music
        acts = [{"type": "stop"}, {"type": "sleep"}]  # quietly: no words, just off
        if ctx.get("ringing"):
            acts.append({"type": "alarm_stop"})
        return Reply("", acts, intent=n)

    async def intent_stop(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        n = it.name
        if not ctx.get("ringing"):
            self._music_off()  # "stop" over music means the music
        acts = [{"type": "stop"}]
        if ctx.get("ringing"):
            acts.append({"type": "alarm_stop"})
        return Reply("", acts, intent=n)

    async def intent_thanks(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        n = it.name
        # A quick "you're welcome", then quiet: brain.py gives this one no follow-up listen.
        return Reply(random.choice(["You're welcome.", "Any time.", "No problem.", "My pleasure."]), intent=n)

    async def intent_repeat(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        n = it.name
        return Reply(conv.last_reply or "I haven't said anything yet.", intent=n)

    async def intent_update_number(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        return Reply(f"My version number is {version.spoken()}.", intent=it.name)

    async def intent_spend(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        return Reply(spend.get(self.settings).spoken(), intent=it.name)

    async def intent_carry_on(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        rest, conv.interrupted = conv.interrupted, ""
        if rest:
            return Reply(rest, intent="carry_on")
        job = self._board.latest() if self._board else None
        if job and job["status"] == "paused":  # "carry on" after a pause or a restart: the job carries on
            self._board.go(job["id"])
            return Reply("Carrying on with " + job["goal"] + ".", intent="carry_on")
        return None  # nothing was cut off: let Claude work out what they mean

    async def intent_time(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        now = self.now()
        n = it.name
        return Reply(templates.say("time", time=spoken_time(now)), intent=n)

    async def intent_date(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        now = self.now()
        n = it.name
        day = f"{DAY_NAMES[now.weekday()]} the {ordinal(now.day)} of {now.strftime('%B')}"
        return Reply(templates.say("date", date=day), intent=n)

    async def intent_help(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        n = it.name
        return Reply("I can set alarms, timers and reminders, tell you the weather, answer questions, "
                     "search the web and remember things about you. Just say hey buddy and ask.", intent=n)
