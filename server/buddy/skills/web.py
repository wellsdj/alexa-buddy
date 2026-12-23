"""Searching the web, jobs on websites and saved accounts."""
from __future__ import annotations

import random
import re

from .. import timing
from .. import places, research
from .base import say_while


# Where things are done, so the helper goes straight there instead of searching around.
PLACES = {
    r"\btennis\b|\bcourts?\b|club ?spark|pen[cs]e?t?s?ford": ("tennis",
        "How (do exactly this, it works): their courts are Pensford Tennis Club in Kew, Richmond (Pensford Avenue, "
        "TW9 4HR; heard as 'Penceford', 'Pentsford' or similar). NOT the Pensford Tennis Club in Somerset/Bristol.\n"
        "1. open_url https://clubspark.lta.org.uk/PensfordTennisClub/Booking/BookByDate#?date=YYYY-MM-DD with the "
        "date they asked about (today if they didn't say).\n"
        "2. Read the booking sheet: which courts are free, and when (the grid takes a few seconds to appear: look "
        "again if it's empty). Signing in: on ClubSpark's 'Sign in to book' page press the 'Login' button (LTA), then "
        "fill_login on the LTA page (it finds their tennis login), then open the same address again.\n"
        "3. To see another day, change the date in the address and open it again.\n"
        "4. Only to book: pick the slot, and ask_user with final=true before confirming.\n"
        "Don't search the web, don't use ClubSpark's 'Find your local tennis event' search, don't visit other sites."),
}


class WebSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "web_search", "description": "Search the web for current or factual info (news, sport, prices, opening times, events).",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
        {"type": "function", "function": {
            "name": "go_online", "description": "Do a job on a website for the user, in a real browser in the "
            "background: booking a tennis court or a table, checking or changing an order, filling in a form, finding "
            "and comparing things across pages. Use when it needs clicking through a site, not just a quick fact "
            "(that's web_search). Put everything they said into task (what, where, when, who for, limits on price). "
            "They can name a site loosely (\"ClubSpark\", \"the tennis place\") or not at all: it finds it. "
            "It asks them before anything final and reports back when done. Several jobs can run at the same "
            "time, each in its own tab: for separate jobs call go_online once for each, straight away, without waiting "
            "for the first to finish (more than three are lined up and start by themselves). For tennis courts (Pensford, ClubSpark) "
            "also fill date, and from/until if they gave times, and book=true only if they asked to book (not just check). "
            "If they ask what's free without a time, first ask what time they're thinking of playing (one short "
            "question); 'any time' means leave from/until empty.",
            "parameters": {"type": "object", "properties": {
                "task": {"type": "string"},
                "date": {"type": "string", "description": "tennis: YYYY-MM-DD, or today / tomorrow / a weekday"},
                "from": {"type": "string", "description": "tennis: start time, 24h HH:MM"},
                "until": {"type": "string", "description": "tennis: end time, 24h HH:MM"},
                "court": {"type": "integer", "description": "tennis: only if they asked for one court number"},
                "book": {"type": "boolean", "description": "tennis: true to book, false to only check what's free"}},
                "required": ["task"]}}},
        {"type": "function", "function": {
            "name": "online_job", "description": "How the job you're doing online is going (status), or stop it.",
            "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["status", "stop"]}},
                           "required": ["action"]}}},
        {"type": "function", "function": {
            "name": "save_account", "description": "Save one of the user's accounts for signing in to websites, when they "
            "tell you about it: label (e.g. \"school email\", \"home email\"), the email or username, and the password "
            "if they give it. Updates it if it's already saved. All kept on their own Mac.",
            "parameters": {"type": "object", "properties": {"label": {"type": "string"}, "email": {"type": "string"},
                                                            "password": {"type": "string"}}, "required": ["label"]}}},
    ]

    async def tool_web_search(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        q = a.get("query", "")
        home = self.settings["location_name"] or ""
        if home and re.search(r"\b(near|nearby|local|richmond|kew|twickenham|my area|round here)\b", q, re.I) \
                and "london" not in q.lower() and "uk" not in q.lower():
            a["query"] = f"{q} ({home}, UK)"  # their Richmond, not the one in Virginia
        if re.search(r"\b(?:last|latest|newest|most recent|current|currently|now|this year|won)\b", q, re.I) and not re.search(r"\b(?:1[89]|20)\d\d\b", q):
            a["query"] += f" (the most recent as of {self.now():%B %Y})"  # (it answered with the World Cup before last)
        await say_while(ctx, "search")
        with timing.span("search"):
            said = ctx.get("said", "")
            query = self.research.full_query(a.get("query", ""), said)
            if places.is_place(a.get("query", "")):
                tell = self.places.disclosure() if ctx.get("say") else ""
                if tell:
                    await ctx["say"](tell)
                found, sources = await self.places.find(q, query, self.llm.web_search, ctx.get("say"))
                ctx.setdefault("sources", []).extend(sources)
            else:
                found = await self.llm.web_search(query, **({"deeper": True} if research.deeper(said) and self.research.live() else {}))
        if ctx.get("speech") is not None and ctx["speech"].cap:
            ctx["speech"].short()  # a look-up is said in a sentence or two (23 Dec 2026: "its answers are too long")
        ctx.setdefault("searched", []).append((a.get("query", ""), found))
        return found, "", []

    async def tool_go_online(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        if not self.online:
            return "going online isn't available", "", []
        task, kind = a.get("task", ""), ""
        for word, (k, how) in PLACES.items():
            if re.search(word, task, re.I):
                task, kind = f"{task}\n\n{how}", k
                break
        want = None
        if kind == "tennis":
            from ..tennis import parse_want
            want = parse_want(a, self.now().date())  # None: not enough to go on, the helper works it out
        r = self.online.start(task, who=ctx.get("speaker", ""), today=self.now().strftime("%A %d %B %Y"),
                              home=self.settings["location_name"] or "", kind=kind, tennis=want)
        if r == "started":
            line = random.choice(["On it.", "Doing that now.", "Okay, I'm on it."])
            return "started in the background; say only the confirmation", line, []
        return r, "", []

    async def tool_online_job(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        if not self.online:
            return "nothing running", "", []
        if a.get("action") == "stop":
            r = self.online.stop()
            return r, ("Okay, I've stopped. Nothing final was done." if r.startswith("stopped") else ""), []
        return self.online.status(), "", []

    async def tool_save_account(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        if not self.online or not self.online.logins:
            return "not available", "", []
        label = self.online.logins.save_account(a.get("label", ""), a.get("email", ""), a.get("password", ""))
        return f'saved "{label}"', f"Got it, saved as your {label}.", []
