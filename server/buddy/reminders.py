"""Reminders you can't miss, and hearing about the ones you did (22 Dec 2026).

A reminder plays your sound, says what it is, and does it again every five minutes for half an hour, until you talk to
Buddy. Say something within a minute of it and it was heard: that's the end of it. Talk later than that and Buddy does
what you asked FIRST, then says "by the way, you missed the reminder you set last night: ...". It never holds up or
rewrites the answer (it used to: an extra Claude call before every such answer, a second slower).

The Mac fires reminders. The desk unit keeps its own copy a few seconds late (alarms.BOARD_LATE_S), so its built-in chime only
sounds if the Mac is off."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .alarms import DAY_NAMES, Alarm, spoken_time

log = logging.getLogger("buddy.reminders")

EVERY_S = 5 * 60
FOR_S = 30 * 60
HEARD_S = 60  # talked to within this long of it: they heard it
SOUND = "reminder"  # data/sounds/reminder.mp3 (or .wav, .m4a): yours, never in the repo
ASKED = re.compile(r"\bmiss(?:ed)?\b|\bwhat (?:was|were) (?:that|the|my) (?:alarm|reminder)|\bany (?:alarms|reminders)\b", re.I)


def when_set(created: float, now: datetime) -> str:
    """"this morning", "last night", "on Tuesday morning", "on 3 December": how you'd say when you set it."""
    then = datetime.fromtimestamp(created, now.tzinfo)
    part = "morning" if 4 <= then.hour < 12 else "afternoon" if 12 <= then.hour < 17 else "evening" if 17 <= then.hour < 21 else "night"
    day = (then - timedelta(hours=4)).date()  # half past midnight still belongs to the night before
    today = (now - timedelta(hours=4)).date()
    ago = (today - day).days
    if ago <= 0:
        return "earlier tonight" if part == "night" else f"this {part}"
    if ago == 1:
        return "last night" if part == "night" else f"yesterday {part}"
    if ago < 7:
        return f"on {DAY_NAMES[day.weekday()]} {part}"
    return f"on {day.day} {day:%B}"


def missed_words(a: Alarm, due: datetime, now: datetime) -> str:
    """What to call one nobody answered: when it was for, when you set it, and what it was."""
    day = "" if due.date() == now.date() else " yesterday" if due.date() == (now - timedelta(days=1)).date() \
        else f" on {DAY_NAMES[due.weekday()]}"
    kind = "reminder" if a.kind == "reminder" else "alarm"
    out = f"the {spoken_time(due)} {kind}{day}" + ("" if a.repeating else f" that you set {when_set(a.created, now)}")
    if a.label:
        out += f": {a.label.rstrip('.')}" if kind == "reminder" else f", called {a.label.rstrip('.')}"
    if a.then:
        out += f". You wanted to be told: {a.then.rstrip('.')}"
    return out


def line(missed: list[str]) -> str:
    if not missed:
        return ""
    if len(missed) == 1:
        return f"Oh, and by the way, you missed {missed[0]}."
    return f"Oh, and by the way, you missed {len(missed)} things. " + " ".join(f"{m[:1].upper()}{m[1:]}." for m in missed)


@dataclass
class Open:
    alarm: Alarm
    due: datetime
    played: float = 0.0  # when it was last heard to finish
    times: int = 0
    done: asyncio.Event = field(default_factory=asyncio.Event)


class Reminders:
    def __init__(self, hub):
        self.hub = hub
        self.open: dict[str, Open] = {}
        self.fired: dict[str, float] = {}
        self.path = hub.settings.data_dir / "missed.json"

    # ---------- going off ----------
    def begin(self, s, a: Alarm) -> bool:
        """It's due. False if it has just gone off already (the desk unit's late copy)."""
        now = time.time()
        if now - self.fired.get(a.id, 0) < 120:
            return False
        self.fired = {k: t for k, t in self.fired.items() if now - t < 3600} | {a.id: now}
        self.open[a.id] = Open(a, self.hub.brain.now())
        self.save()
        self.hub._soon(self._run(s, self.open[a.id]))
        return True

    async def _run(self, s, o: Open) -> None:
        a, start = o.alarm, time.time()
        try:
            while not o.done.is_set():
                s = self._where(s)
                if s is not None:
                    await self._play(s, o)
                o.times += 1
                last = o.times * EVERY_S > FOR_S + 0.01
                wait = HEARD_S if last else start + o.times * EVERY_S - time.time()
                try:
                    await asyncio.wait_for(o.done.wait(), timeout=max(0.01, wait))
                except asyncio.TimeoutError:
                    if last:
                        self._missed(o)
        finally:
            if self.open.get(a.id) is o:
                del self.open[a.id]
            self.save()

    def _where(self, s):
        """The same place if it's still there, else the desk unit, else an open page."""
        live = list(self.hub.sessions.values())
        return s if s in live else next(iter(self.hub.devices()), None) or next((x for x in live if x.role == "ui"), None)

    async def _play(self, s, o: Open) -> None:
        hub, a = self.hub, o.alarm
        busy = not s.floor.urgent_waiting() and await hub.pause_for_alarm(s)
        text = (f"Here's your reminder: {a.label}." if a.label else "This is your reminder.") if not o.times else \
            (f"Reminder: {a.label}." if a.label else "This is your reminder again.")
        said = await hub.announce(s, text, urgent=True, sound=SOUND, give_up_s=EVERY_S - 30)
        if said:
            o.played = time.time()
        if busy:
            hub._soon(hub._resume_after_alarm(s, s.turns))

    # ---------- hearing about it ----------
    def talked(self) -> None:
        """You're talking to Buddy. A reminder said in the last minute was heard; any other open one was missed."""
        now = time.time()
        for o in list(self.open.values()):
            if o.done.is_set() or not o.times and not o.played:
                continue  # it hasn't been said yet
            if o.played and now - o.played <= HEARD_S:
                o.done.set()
            else:
                self._missed(o)

    def _missed(self, o: Open) -> None:
        if o.done.is_set():
            return
        o.done.set()
        self.hub.brain.add_missed(missed_words(o.alarm, o.due, self.hub.brain.now()))
        self.hub.record("reminder_missed", id=o.alarm.id, what=o.alarm.label[:200])

    async def tell(self, s) -> None:
        """After their task is done: what they missed, in one go."""
        brain = self.hub.brain

        def now_or_never():
            text = line(brain.clear_missed())
            return {"text": text} if text else None
        waiting = list(brain.missed)
        if waiting:
            await self.hub.announce(s, line(waiting), ready=now_or_never, quiet_s=0.4)

    # ---------- a restart forgets nothing ----------
    def save(self) -> None:
        now = self.hub.brain.now()
        rows = list(self.hub.brain.missed) + [missed_words(o.alarm, o.due, now) for o in self.open.values() if not o.done.is_set()]
        try:
            self.path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        except OSError as e:
            log.warning("couldn't save what was missed: %s", e)

    def load(self) -> None:
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, str) and r not in self.hub.brain.missed:
                self.hub.brain.add_missed(r)
