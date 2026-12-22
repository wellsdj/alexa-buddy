"""Alarms, timers, reminders and smart reminders."""
from __future__ import annotations

import re
import time

from .. import intents
from ..alarms import human_duration
from .base import Reply, _WORDS, _number_pick


_EVERY = re.compile(r"\b(?:every|each)\s+(single\s+)?(day|morning|evening|night|weekday|school day|weekend|"
                    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?\b|\b(daily|on weekdays|on school days)\b", re.I)


def repeat_of(a: dict, ctx: dict) -> str | None:
    """The repeat Claude gave, or, if it left it out, the one they plainly asked for ("every morning at ten past seven"
    was set for one day only, Dec 2026)."""
    given = str(a.get("repeat") or "").strip()
    if given and given.lower() != "none":
        return given
    m = _EVERY.search(str(ctx.get("said") or ""))
    if not m or a.get("date"):
        return None
    word = (m.group(2) or m.group(3)).lower()
    if "weekday" in word or "school" in word:
        return "weekdays"
    if word == "weekend":
        return "weekends"
    return word[:3] if word.endswith("day") and word != "day" else "daily"


class AlarmSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "set_alarm", "description": "Set an alarm (rings until stopped). Only when they say alarm or wake me: "
            "\"remind me\" is set_reminder, whatever the time.",
            "parameters": {"type": "object", "properties": {
                "time": {"type": "string", "description": "24h local time HH:MM"},
                "repeat": {"type": "string", "description": "none, daily, weekdays, weekends, or days like 'mon,wed'"},
                "date": {"type": "string", "description": "YYYY-MM-DD, only for a one-off on a specific day"},
                "label": {"type": "string"},
                "then": {"type": "string", "description": "ONLY the things to remind them of once they're up, short "
                                                          "('take your PE kit; text Sam'). No greeting, no weather (that's "
                                                          "told anyway). For 'wake me at 8, tell me the weather and remind "
                                                          "me to...': ONE alarm with this, not separate reminders."},
                "sound": {"type": "integer", "description": "alarm sound number, only if the user said one"}},
                "required": ["time"]}}},
        {"type": "function", "function": {
            "name": "set_timer", "description": "Start a countdown timer.",
            "parameters": {"type": "object", "properties": {
                "seconds": {"type": "integer"}, "label": {"type": "string"}}, "required": ["seconds"]}}},
        {"type": "function", "function": {
            "name": "set_reminder", "description": "Remind the user of something, at a time or after a delay.",
            "parameters": {"type": "object", "properties": {
                "text": {"type": "string", "description": "what to remind them, e.g. 'take the bins out'"},
                "time": {"type": "string", "description": "24h local HH:MM"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "repeat": {"type": "string"},
                "in_seconds": {"type": "integer"}}, "required": ["text"]}}},
        {"type": "function", "function": {
            "name": "schedule_check", "description": "A smart reminder: at a set time (once, or repeating) you check "
            "something yourself (their homework on Bromcom, their timetable, the weather, the web) and only speak up if "
            "there's something worth telling them. Use it whenever a reminder depends on something, e.g. 'every Friday, "
            "check if I've got Food Tech homework and if I do, remind me a few days before it's due'. If they didn't say "
            "a time, pick a sensible one (after school, 4:30 PM) and say it.",
            "parameters": {"type": "object", "properties": {
                "task": {"type": "string", "description": "everything to do then, in full: what to check, and what to "
                         "tell them or set up if you find something (e.g. 'Check Bromcom for Food Tech homework. If "
                         "there is some, tell them what it is and when it's due, and set a reminder 3 days before')"},
                "label": {"type": "string", "description": "a few words, e.g. 'Food Tech homework'"},
                "time": {"type": "string", "description": "24h local HH:MM"},
                "repeat": {"type": "string", "description": "e.g. 'fridays', 'weekdays', 'daily'; empty = once"},
                "date": {"type": "string", "description": "YYYY-MM-DD, only for a one-off on a specific day"}},
                "required": ["task", "time"]}}},
        {"type": "function", "function": {
            "name": "list_alarms", "description": "List alarms, timers, reminders and smart reminders (checks) with their ids. history: also "
            "what happened to them in the last few days (set, changed, went off, cancelled, missed): read it before saying anything about "
            "a past alarm.",
            "parameters": {"type": "object", "properties": {
                "history": {"type": "boolean"}, "days": {"type": "integer", "description": "how far back, default 3"}}}}},
        {"type": "function", "function": {
            "name": "change_alarm", "description": "Change an alarm, reminder or smart reminder that is already set (move "
            "its time, rename it, change its days) and keep everything else about it. Use the id from the 'Set right now' "
            "list. Give only what changes.",
            "parameters": {"type": "object", "properties": {
                "id": {"type": "string"}, "time": {"type": "string", "description": "24h local HH:MM"},
                "label": {"type": "string"}, "repeat": {"type": "string", "description": "none, daily, weekdays, weekends, or days"},
                "date": {"type": "string", "description": "YYYY-MM-DD"}}, "required": ["id"]}}},
        {"type": "function", "function": {
            "name": "cancel_alarm", "description": "Cancel alarms/timers/reminders/checks by id (see list_alarms), or all of a kind.",
            "parameters": {"type": "object", "properties": {
                "ids": {"type": "array", "items": {"type": "string"}},
                "all_of_kind": {"type": "string", "description": "alarm, timer, reminder, check or all"}}}}},
    ]

    def _alarm_sound(self, al, conv: Conversation, said: str) -> str:
        """Pick the alarm's sound: the one they named, else ask "one or two?" when there's a choice.
        Returns the question to add to the reply, or ""."""
        names = self.sounds.names() if self.sounds else []
        if al.kind != "alarm" or not names:
            return ""
        m = re.search(r"\b(?:sound|tone|ringtone|ring)\s*(?:number\s*)?(\w+)", said or "", re.I)
        n = _number_pick(m.group(1)) if m else None
        if n and 1 <= n <= len(names):
            self.alarms.set_sound(al.id, n)
            return ""
        if len(names) == 1:
            self.alarms.set_sound(al.id, 1)
            return ""
        self.alarms.set_sound(al.id, int(self.settings["default_alarm_sound"]))  # until they answer
        if self.settings["alarm_sound_picked"]:
            return ""  # they've picked before: that's the one, without asking every time ("use sound two" still works)
        conv.pending = {"intent": "alarm_sound", "id": al.id}
        options = [_WORDS[i] for i in range(1, min(len(names), 9) + 1)]
        return f"Which alarm sound, {', '.join(options[:-1])} or {options[-1]}?"

    def _list_alarms_spoken(self, kind: str | None = None) -> str:
        now = time.time()
        items = [x for _, x in self.alarms.upcoming(now, horizon_s=400 * 86400, limit=100)]
        seen, uniq = set(), []
        for x in items:
            if x.id not in seen:
                seen.add(x.id)
                uniq.append(x)
        if kind == "timer":
            uniq = [x for x in uniq if x.kind == "timer"]
            if not uniq:
                return "You don't have any timers running."
        if not uniq:
            return "You don't have any alarms, timers or reminders set right now (one that already went off is gone from the list)."
        descs = [self.alarms.describe(x, now) for x in uniq[:6]]
        head = f"You have {len(uniq)}: " if len(uniq) > 1 else "You have "
        body = ", ".join(descs[:-1]) + (", and " if len(descs) > 1 else "") + descs[-1]
        more = f" Plus {len(uniq) - 6} more." if len(uniq) > 6 else ""
        return head + body + "." + more

    async def tool_set_alarm(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        what = a.get("then") or a.get("label")
        if what and self._meant_a_reminder(conv, ctx):
            return await self.tool_set_reminder({**a, "text": what}, conv, ctx)
        al = self.alarms.add_alarm(a["time"], repeat_of(a, ctx), a.get("label", ""), a.get("date") or None)
        c = self.alarms.confirm_text(al)
        if a.get("then"):
            self.alarms.set_then(al.id, a["then"])
            c = f"{c} When you're up I'll tell you the weather and remind you: {a['then'].strip().rstrip('.')}."
        ask = self._alarm_sound(al, conv, f"sound {a['sound']}" if a.get("sound") else ctx.get("said", ""))
        if ask:
            c = f"{c} {ask}"
        return f"ok id={al.id}: {c}", c, []

    async def tool_set_timer(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        al = self.alarms.add_timer(int(a["seconds"]), a.get("label", ""))
        c = self.alarms.confirm_text(al)
        return f"ok id={al.id}", c, []

    @staticmethod
    def _meant_a_reminder(conv: Conversation, ctx: dict) -> bool:
        """"Remind me about something." "When?" "Eight, ring the dentist.": that's a reminder, not an alarm to wake up to."""
        said = [ctx.get("said") or ""] + [t.get("content", "") for t in conv.history[-3:] if t.get("role") == "user"]
        said = " ".join(x for x in said if isinstance(x, str)).lower()
        return "remind" in said and not re.search(r"\balarm|\bwake|\bget me up", said)

    async def tool_set_reminder(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        if a.get("in_seconds"):
            al = self.alarms.add_reminder_in(int(a["in_seconds"]), a["text"])
            c = f"Okay, I'll remind you to {self.alarms._to_do(a['text'])} in {human_duration(int(a['in_seconds']))}."
        elif a.get("time"):
            al = self.alarms.add_alarm(a["time"], repeat_of(a, ctx), a["text"], a.get("date") or None,
                                       kind="reminder")
            c = self.alarms.confirm_text(al)
        else:
            return "error: need time or in_seconds; ask the user when", "", []
        return f"ok id={al.id}", c, []

    async def tool_schedule_check(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        if ctx.get("scheduled"):
            return "error: you can't set up a new check from inside a check; use set_reminder", "", []
        al = self.alarms.add_check(a["time"], a["task"], a.get("repeat") or None, a.get("label", ""),
                                   a.get("date") or None)
        c = self.alarms.confirm_text(al)
        return f"ok id={al.id}: {c}", c, []

    async def tool_list_alarms(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        now = time.time()
        rows = [f"{x.id}: {self.alarms.describe(x, now)}" for x in self.alarms.list()]
        out = "\n".join(rows) or "none"
        if a.get("history"):
            out = (f"Set now: {out}\nWhat happened, oldest first: "
                   + self.alarms.history_text(max(1, min(60, int(a.get("days") or 3)))))
        return out, "", []

    async def tool_change_alarm(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        try:
            al = self.alarms.edit(a.get("id", ""), a.get("time") or None, a.get("label"), a.get("repeat"),
                                  a.get("date") or None)
        except ValueError:
            return "error: that time isn't valid", "", []
        if al is None:
            now = time.time()
            rows = "; ".join(f"{x.id}: {self.alarms.describe(x, now)}" for x in self.alarms.list()) or "nothing is set"
            return f"error: no alarm with that id. What is set: {rows}", "", []
        said = self.alarms.confirm_text(al)
        c = said if al.kind == "reminder" else f"Done, {said[:1].lower()}{said[1:]}"
        return f"ok id={al.id}: {c}", c, []

    async def tool_cancel_alarm(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        if a.get("all_of_kind"):
            k = a["all_of_kind"]
            count = self.alarms.cancel_all(None if k == "all" else k)
            return f"cancelled {count}", f"Done, cancelled {count}." if count else "There was nothing to cancel.", []
        gone = [self.alarms.cancel(i) for i in a.get("ids", [])]
        gone = [g for g in gone if g]
        if not gone:
            return "error: no such id; call list_alarms", "", []
        c = "Cancelled " + " and ".join(self.alarms.describe(g) for g in gone) + "."
        return "cancelled", c, []

    async def intent_snooze(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        n = it.name
        minutes = a.get("minutes") or int(self.settings["snooze_minutes"])
        last = self.alarms.get(ctx["ringing"]) if ctx.get("ringing") else self.alarms.last_fired()
        if not ctx.get("ringing") and not last:
            return Reply("There's nothing ringing to snooze.", intent=n)
        self.alarms.snooze(last, minutes)
        return Reply(f"Okay, snoozing for {minutes} minutes.", [{"type": "alarm_stop", "quiet": True}], intent=n)

    async def intent_alarm_sounds(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        """"Play me the alarm sounds": each one on the desk unit for a few seconds, then ask which."""
        names = self.sounds.names() if self.sounds else []
        if not names:
            return Reply("You haven't got any alarm sounds yet. Put some in the alarm sounds folder.", intent=it.name)
        mine = [x for x in self.alarms._items.values() if x.kind == "alarm"]
        newest = max(mine, key=lambda x: x.created).id if mine else ""
        return Reply(f"You've got {len(names)}. Here they are.",
                     [{"type": "alarm_sounds_preview", "alarm": newest}], intent=it.name)

    async def intent_alarm_list(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        n = it.name
        return Reply(self._list_alarms_spoken(a.get("kind")), intent=n)

    async def intent_timer_left(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        now = time.time()
        timers = [x for x in self.alarms.list() if x.kind == "timer" and x.at > now]
        if len(timers) != 1:
            return None
        left = int(timers[0].at - now)
        left = left if left < 90 else round(left / 60) * 60 if left % 60 in (*range(0, 6), *range(55, 60)) else left // 5 * 5
        return Reply(f"{human_duration(left)[:1].upper()}{human_duration(left)[1:]}.", intent=it.name)

    async def intent_cancel_that(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        """"Cancel that", just after setting something: that thing. Anything less clear is Claude's to work out."""
        mine = [x for x in self.alarms.list() if it.args["what"] in ("that", "it", "one") or x.kind == it.args["what"]]
        new = [x for x in mine if time.time() - (x.created or 0) < 180]
        pick = new[-1:] if new else [x for x in mine if x.kind == "timer"] if it.args["what"] == "timer" else []
        if len(pick) != 1 or (self.online and self.online.busy):
            return None
        self.alarms.cancel(pick[0].id)
        return Reply(f"{pick[0].kind.capitalize() if pick[0].kind != 'check' else 'That'}{'' if pick[0].kind != 'check' else ' is'} "
                     f"cancelled.", intent=it.name)

    async def intent_alarm_cancel_all(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        n = it.name
        count = self.alarms.cancel_all(a.get("kind"))
        what = a.get("kind", "alarm")
        if not count:
            return Reply(f"You don't have any {what}s set.", intent=n)
        return Reply(f"Done, I've cancelled {count} {what}{'s' if count != 1 else ''}.", intent=n)

    async def intent_timer(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        n = it.name
        al = self.alarms.add_timer(a["seconds"], a.get("label", ""))
        return Reply(self.alarms.confirm_text(al), intent=n)

    async def intent_alarm_in(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        n = it.name
        self.alarms.add_timer(a["seconds"], "", kind="alarm")
        return Reply(f"Okay, I'll wake you in {human_duration(a['seconds'])}.", intent=n)

    async def intent_alarm(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        n = it.name
        al = self.alarms.add_alarm(a["time"], a.get("repeat") or None, a.get("label", ""), a.get("date"))
        ask = self._alarm_sound(al, conv, ctx.get("said", ""))
        if ask:
            return Reply(f"{self.alarms.confirm_text(al)} {ask}", intent="alarm_ask", follow_up=True)
        return Reply(self.alarms.confirm_text(al), intent=n)

    async def intent_alarm_needs_time(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        n = it.name
        conv.pending = {"intent": "alarm_time"}
        return Reply("What time should I set it for?", intent=n, follow_up=True)

    async def intent_reminder(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        n = it.name
        if "seconds" in a:
            al = self.alarms.add_reminder_in(a["seconds"], a["text"])
            return Reply(f"Okay, I'll remind you to {self.alarms._to_do(a['text'])} in {human_duration(a['seconds'])}.", intent=n)
        al = self.alarms.add_alarm(a["time"], a.get("repeat") or None, a["text"], a.get("date"), kind="reminder")
        return Reply(self.alarms.confirm_text(al), intent=n)
