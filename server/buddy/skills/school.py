"""Their timetable and the school portal."""
from __future__ import annotations

import random
import re
import time

from .base import Reply


TIMETABLE_Q = re.compile(r"\b(what('?s| is| do i have| have i got| lessons?)\b.*\b(today|tomorrow|monday|tuesday|"
                         r"wednesday|thursday|friday)\b|what'?s my day|my timetable|timetable|what lessons|"
                         r"which lessons|what have i got (today|tomorrow|next)|^(this|it'?s) week [ab]\b)")

DO_SOMETHING = re.compile(r"\b(remind|reminder|alarm|timer|set (a|an|me|up)|schedule|book|cancel|email|message|text|"
                          r"tell me (if|when|whether)|check (if|whether|for|my)|let me know|every (day|week|monday|"
                          r"tuesday|wednesday|thursday|friday|saturday|sunday|weekday))\b")

# Dec 2026: "What's the weather today?" was answered with today's lessons.
NOT_LESSONS = re.compile(r"\b(weather|forecast|rain\w*|umbrella|temperature|sunny|snow\w*|windy?|how (hot|cold|warm))\b")


class SchoolSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "school", "description": "Check the user's school portal (Bromcom) online: homework coming up, "
            "what their day/timetable is today or another day, or anything else on it. Runs in the background and "
            "reports back. what: homework | today | timetable | other. detail: anything specific they asked.",
            "parameters": {"type": "object", "properties": {
                "what": {"type": "string", "enum": ["homework", "today", "timetable", "other"]},
                "detail": {"type": "string"},
                "check_now": {"type": "boolean", "description": "true only if they ask you to check again right now "
                              "(homework is already checked every morning at 5)"}}, "required": ["what"]}}},
        {"type": "function", "function": {
            "name": "timetable", "description": "Their school timetable (Week A / Week B), instantly, no going online: "
            "what lessons they have on a day. day: today, tomorrow, a weekday name, or YYYY-MM-DD. this_week: set only "
            "when they tell you whether this week is week A or week B.",
            "parameters": {"type": "object", "properties": {"day": {"type": "string"},
                                                            "subject": {"type": "string", "description": "a subject they "
                                                                        "asked about (\"do I have PE?\"), if any"},
                                                            "this_week": {"type": "string", "enum": ["A", "B"]}}}}},
    ]

    def _timetable_quick(self, text: str, conv: Conversation | None = None) -> Reply | None:
        t0 = text.lower()
        # Not a timetable question if it asks Buddy to *do* something (Dec 2026: "set a reminder on Friday to check my
        # Food Tech ingredients" got "No, no Food Tech on Friday"), or corrects itself mid-sentence ("today, or
        # tomorrow, sorry"): those go to Claude, with the whole conversation.
        if DO_SOMETHING.search(t0) or NOT_LESSONS.search(t0):
            return None
        if re.search(r"\bwhat(?:'s| is)? (?:the )?(?:day|date)\b|\bwhat(?:'s| is) today\b|\bwhat day is it\b", t0) \
                and not re.search(r"\b(lesson|class|school|timetable|period)", t0):
            return None  # "what is today?" wants the day and date, not the lessons (Dec 2026)
        days = re.findall(r"\b(today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", t0)
        if len(set(days)) > 1 and re.search(r"\b(or|sorry|i mean|actually|no wait)\b", t0):
            return None
        if (conv and conv.last_intent == "timetable" and
                re.search(r"\b(slow(er|ly)?|again|repeat|one more time|what was that)\b", t0)):
            return Reply(conv.last_reply, intent="timetable")  # already slow and clear: say it again
        m = None if re.match(r"\W*(what|which|when)\b", t0) else re.search(
            r"\b(?:do|have) i (?:have|got) (?:any |a )?([a-z][a-z. ]*?)(?: lessons?)? (today|tomorrow|on \w+day|\w+day)\b", t0)
        if m and "homework" not in m.group(1) and m.group(1).strip() not in ("", "to", "on", "for"):
            return self._have_lesson(m.group(1).strip(), m.group(2))
        # Any other way of asking about one subject on a day: "is there PE tomorrow", "got maths on Friday?"
        day = re.search(r"\b(today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", t0)
        if day and "homework" not in t0 and not re.match(r"\W*(what|which)\b", t0):
            subj = self._subject_in(t0)
            if subj:
                return self._have_lesson(subj, day.group(1))
        return self._timetable_day(text)

    def _subject_in(self, t: str) -> str:
        """A school subject named in what they said ("pe", "maths", "food tech"...), or ''."""
        from ..timetable import Timetable
        names = {l.get("subject", "").lower() for w in Timetable(self.settings.data_dir).load().get("weeks", {}).values()
                 for day in w.values() for l in day}
        extra = ["pe", "p.e.", "pee", "p e", "maths", "math", "dt", "re", "r.e.", "computing", "food", "cs"]
        for n in sorted(names | set(extra), key=len, reverse=True):
            if n and re.search(rf"(?<![a-z]){re.escape(n)}(?![a-z])", t):
                return n
        return ""

    def _have_lesson(self, subject: str, when: str) -> Reply | None:
        from ..timetable import Timetable, which_day
        from ..school_calendar import SchoolCalendar
        tt = Timetable(self.settings.data_dir)
        day = which_day(when, self.now())
        why = SchoolCalendar(self.settings.data_dir).why_off(day)
        if why:
            return Reply(f"No, {day:%A} is {why}, so no lessons.", intent="timetable")
        _, lessons = tt.day(day)
        names = [l.get("subject", "") for l in lessons]
        aliases = {"pe": "PE", "p.e.": "PE", "pee": "PE", "p e": "PE", "pea": "PE", "maths": "Maths", "math": "Maths", "dt": "Design Technology",
                   "re": "RE", "r.e.": "RE", "computing": "Computer Studies", "food": "Food Tech", "cs": "Computer Studies"}
        want = aliases.get(subject, subject).lower()
        if not names or not want or want in ("lessons", "school", "class", "classes"):
            return None
        hits = [i for i, n in enumerate(names, 1) if want in n.lower() or n.lower() in want]
        label = "tomorrow" if "tomorrow" in when else ("today" if "today" in when else f"on {day:%A}")
        if hits:
            when_s = " and ".join(f"period {i}" for i in hits)
            return Reply(f"Yes, you've got {names[hits[0] - 1]} {label}, {when_s}.", intent="timetable")
        shown = aliases.get(subject) or (subject.upper() if len(subject) <= 2 else subject.title())
        return Reply(f"No, no {shown} {label}.", intent="timetable")

    def _timetable_day(self, text: str) -> Reply | None:
        """"What have I got today?", "what's my day tomorrow?", "what lessons on Friday?": straight from the
        timetable, instantly. Never online."""
        t = text.lower()
        if "homework" in t or not TIMETABLE_Q.search(t):
            return None
        from ..timetable import Timetable, which_day
        tt = Timetable(self.settings.data_dir)
        wk = re.search(r"\b(?:this|it'?s) (?:is )?week ([ab])\b", t)
        if wk:
            tt.set_this_week(wk.group(1), self.now().date())
        said = tt.spoken(which_day(t, self.now()))
        if said.startswith("I don't know yet"):
            return Reply("Is this week A or week B?", intent="timetable", follow_up=True)
        return Reply(said, intent="timetable", keep=True)

    def _school_task(self, what: str, detail: str) -> str:
        portal = self.settings["school_portal_url"] or "the Bromcom student portal (search for the Bromcom " \
            "student login" + (f" for {self.settings['school_name']}" if self.settings["school_name"] else "") + ")"
        jobs = {
            "homework": "Open the Homework section from the menu. If a subject was asked about (e.g. Food Tech), pick "
                        "that subject in the homework page's subject filter first, and only open that subject's homework. "
                        "To see what a piece involves, click its pencil icon (the item marked '(icon: pencil)'), read it, "
                        "then go back. Don't ask the user anything: decide yourself (skip subjects they said they don't "
                        "care about). In the summary keep it SHORT and spoken: for each piece one sentence: subject, due "
                        "day, and what to do in a few words (a summary, not the teacher's whole text; mention attached "
                        "lists like ingredients only if they asked). Soonest first. Leave out anything due today or "
                        "earlier, and anything "
                        f"already handed in: only due {(self.now() + __import__('datetime').timedelta(days=1)):%A %d %B} "
                        "or later.",
            "today": f"Find today's ({self.now():%A %d %B}) timetable: each lesson in order with the time, subject, "
                     "teacher and room, plus any homework due today.",
            "timetable": "Find the timetable (the day they asked about, or this week): lessons with times and rooms.",
            "other": "Find what they asked about.",
        }
        accts = self.online.logins.account_list() if self.online and self.online.logins else []
        school = next((a for a in accts if re.search(r"school|bromcom|\.sch\.|\.school\b", f"{a['label']} {a['email']}", re.I)), None)
        acct = f" Their school account is {school['email']} (saved as \"{school['label']}\")." if school else ""
        return (f"On the user's school portal: {portal}.{acct} Sign in with the school account (use 'Sign in with Google' "
                "or 'Sign in with Microsoft' if offered: the school account may already be signed in to this browser; "
                "if it asks for an email or password, use fill_login with their school account, or ask_user for them and "
                f"save_login as their \"school email\" once it works). {jobs.get(what, jobs['other'])} {detail}".strip()
                + " In the summary, say it like a friend would, briefly, most urgent first.")

    async def tool_school(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        at, ready = self.homework_ready
        fresh = ready and time.strftime("%Y-%m-%d", time.localtime(at)) == self.now().strftime("%Y-%m-%d")
        if a.get("what") == "homework" and fresh and not a.get("check_now"):
            return (f"You checked Bromcom yourself at {time.strftime('%H:%M', time.localtime(at))} this morning: "
                    f"{ready} Tell them, briefly, only what's due tomorrow ({self.now() + __import__('datetime').timedelta(days=1):%A}) "
                    "or later: never anything due today or before. No need to check again.", "", [])
        if ctx.get("scheduled"):
            # A scheduled check needs the answer now, not a job that reports back later.
            if a.get("what") == "homework" and not fresh and self.refresh_homework:
                if await self.refresh_homework():
                    at, ready = self.homework_ready
                    fresh = bool(ready)
            if a.get("what") == "homework" and fresh:
                return (f"Their homework on Bromcom, read at {time.strftime('%H:%M', time.localtime(at))} "
                        f"today: {ready}", "", [])
            return "couldn't read the school portal just now", "", []
        if not self.online:
            return "going online isn't available", "", []
        r = self.online.start(self._school_task(a.get("what", "homework"), a.get("detail", "")),
                              who=ctx.get("speaker", ""), today=self.now().strftime("%A %d %B %Y"),
                              home=self.settings["location_name"] or "", kind=f"school_{a.get('what', 'other')}")
        if r == "started":
            return "started: you're checking it now; say only the confirmation", random.choice([
                "Checking your homework now.", "On it, looking at Bromcom now."]), []
        return r, "", []

    async def tool_timetable(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        from ..timetable import Timetable, which_day
        tt = Timetable(self.settings.data_dir)
        if a.get("this_week"):
            tt.set_this_week(a["this_week"], self.now().date())
        if a.get("subject"):
            r = self._have_lesson(a["subject"].lower().strip(), a.get("day", "today") or "today")
            if r:
                return r.text + " (Say exactly this.)", "", []
        return tt.spoken(which_day(a.get("day", "today"), self.now())) + " (Say exactly this, week letter included.)", "", []
