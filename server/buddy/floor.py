"""The floor: who gets to talk, and when. One per Session.

Buddy has two reasons to speak:
- You said something. That's a turn (Hub.respond): it has the floor until it's over, and speaks through Session.speak.
- Something came up by itself: a reminder, a text, a job online that finished, a call that ended. Those used to each
  decide for themselves when to start, so they cut each other (and you) off. Now they all call say(), which puts them
  in one queue and says them one at a time, when nobody is talking.

Rules, in the order they matter:
1. Never over you, a phone call, a ringing alarm, or something Buddy is already saying.
2. Urgent lines (a reminder that's due) go first. The hub pauses the conversation for those; the rest wait for it to end.
3. A line that's no longer true when its moment comes isn't said (ready() returns None).
4. A line that never gets its chance is kept as "missed" and mentioned next time you talk. It never just barges in.
"""
from __future__ import annotations

import asyncio
import contextvars
import itertools
import logging
import time
from dataclasses import dataclass, field

log = logging.getLogger("buddy.floor")

# The queued line being said by this task, if it is one (mouth.py checks it's still all right to start).
current: contextvars.ContextVar["Line | None"] = contextvars.ContextVar("buddy_floor_line", default=None)
LOOK_AGAIN_S = 0.1
QUESTION_OPEN_S = 60  # after Buddy asks something, how long other news waits for the answer
GIVE_UP_S = 10 * 60


@dataclass
class Line:
    text: str
    listen: bool = False  # it's a question: listen for the answer
    note: str = ""  # kept with it in the conversation (not said)
    pending: dict | None = None  # the question it leaves open (Conversation.pending)
    sound: str = ""  # a little sound first ("message_received")
    audio: str = ""  # a finished sound file to play instead of making the voice (the Buddy 2 opening); text is what it says
    urgent: bool = False
    quiet_s: float = 0.0  # wait until Buddy has been quiet this long
    ready: object = None  # called just before it's said: None = don't bother, or a dict of changes to this line
    missed: str = ""  # what to call it if it never gets said ("a text from Sam")
    awake_only: bool = False  # not while Buddy's been told "off"
    until: float = 0.0
    n: int = 0
    noted: bool = False  # it's in the conversation already
    refused: bool = False  # someone started talking before it made a sound
    done: asyncio.Future = field(default=None, repr=False)


class Floor:
    def __init__(self, hub, session):
        self.hub = hub
        self.s = session
        self.waiting: list[Line] = []
        self.saying: Line | None = None
        self._count = itertools.count()
        self._task: asyncio.Task | None = None

    # ---------- what's going on ----------
    def doing(self) -> str:
        """In one word: call | ringing | talking | listening | thinking | idle."""
        s = self.s
        if getattr(s, "call", None) is not None:
            return "call"
        if getattr(s, "ringing", None):
            return "ringing"
        ep = getattr(s, "endpointer", None)
        if s.state == "listening" and getattr(s, "silent", None) == "soft" and ep is not None and not ep.started:
            return "idle"  # only staying nearby in case they carry on (no light), and nobody has: news can be said
        if s.state in ("speaking", "listening"):
            return "talking" if s.state == "speaking" else "listening"
        return "thinking" if s.state == "thinking" or s.turn_running else "idle"

    @property
    def free(self) -> bool:
        """Nobody is talking, and no conversation is waiting to be picked back up."""
        return self.doing() == "idle" and getattr(self.s, "paused", None) is None

    def open_for(self, line: Line) -> bool:
        """Is this a good moment for this line?"""
        if line.urgent:  # (an answer being worked out is held back by the hub: it's said afterwards)
            return self.doing() in ("idle", "thinking")
        conv, now = self.hub.conv, time.time()
        spoke_at = self.hub.last_spoke_at or 0
        if not self.free or now - spoke_at < line.quiet_s or (line.awake_only and not self.hub.awake):
            return False
        asked = conv.pending is not None and conv.pending is not line.pending
        return not (asked and now - max(spoke_at, conv.last_active or 0) < QUESTION_OPEN_S)

    def urgent_waiting(self) -> bool:
        return any(x.urgent for x in self.waiting) or bool(self.saying and self.saying.urgent)

    # ---------- saying something ----------
    async def say(self, text: str = "", *, give_up_s: float = GIVE_UP_S, **kw) -> bool:
        """Queue a line and wait until it's been said. False: it wasn't (not needed any more, or never a chance).
        Don't wait for this from inside a turn (Hub.respond): the line is waiting for the turn to end."""
        line = Line(text, until=time.time() + give_up_s, n=next(self._count), **kw)
        line.done = asyncio.get_running_loop().create_future()
        self.waiting.append(line)
        if self._task is None or self._task.done():
            # Its own clean context: not the speed timer of whichever turn happened to queue the first line.
            self._task = asyncio.create_task(self._run(), context=contextvars.Context())
        return await line.done

    async def turn_waits(self) -> None:
        """An answer is ready, but a reminder came up meanwhile: that's said first, not talked over."""
        end = time.monotonic() + 30
        while self.urgent_waiting() and time.monotonic() < end:
            await asyncio.sleep(LOOK_AGAIN_S)

    def close(self) -> None:
        """The desk unit (or page) has gone: keep what was waiting for next time."""
        if self._task and not self._task.done():
            self._task.cancel()
        for line in self.waiting + ([self.saying] if self.saying else []):
            self._finish(line, False)
        self.waiting, self.saying = [], None

    def _finish(self, line: Line, said: bool, keep: bool = True) -> None:
        if line.done.done():
            return
        if not said and keep and line.missed:
            self.hub.brain.add_missed(line.missed)
        line.done.set_result(said)

    async def _run(self) -> None:
        while self.waiting:
            for line in [x for x in self.waiting if time.time() > x.until]:
                self.waiting.remove(line)
                log.info("never a good moment for: %s", line.text[:80])
                self._finish(line, False)
            line = next((x for x in sorted(self.waiting, key=lambda x: (not x.urgent, x.n)) if self.open_for(x)), None)
            if line is None:
                await asyncio.sleep(LOOK_AGAIN_S)
                continue
            self.waiting.remove(line)
            self.saying = line
            try:
                said = await self._say(line)
            except Exception:  # noqa: BLE001 - one line going wrong mustn't silence the rest
                log.exception("couldn't say: %s", line.text[:80])
                said = False
            if said is None:  # someone started talking first: it keeps its place
                self.waiting.append(line)
            else:
                self._finish(line, said, keep=False)
            self.saying = None
            await asyncio.sleep(0)  # let whoever asked for it carry on before the next one

    async def _say(self, line: Line) -> bool | None:
        s, hub = self.s, self.hub
        if line.ready is not None:
            changes = line.ready()
            if changes is None:
                return False
            for k, v in changes.items():
                setattr(line, k, v)
        if not line.text:
            return False
        if line.sound:
            await hub.play_user_sound(s, line.sound)
            line.sound = ""
            if not self.open_for(line):
                return None
        before = hub.conv.pending
        if line.pending is not None:
            hub.conv.pending = line.pending
        if not line.noted:
            line.noted = True
            hub.conv.add("assistant", line.text, line.note)
            await hub.broadcast_ui({"type": "event", "kind": "transcript", "session": s.id, "role": "assistant",
                                    "text": line.text})
        line.refused = False
        token = current.set(line)
        try:
            if line.audio:
                await s.speak_file(line.audio, line.text)
            else:
                await s.speak(line.text, then_listen=line.listen)
        except Refused:
            pass
        finally:
            current.reset(token)
        if line.refused:
            if line.pending is not None and hub.conv.pending is line.pending:
                hub.conv.pending = before
            return None
        return True


class Refused(Exception):
    """A queued line was about to start, but someone else has started talking."""


async def before_first_sound(floor: Floor) -> None:
    """mouth.py calls this just before an answer or a queued line makes its first sound. A voice takes a moment to
    make, and things can change meanwhile."""
    line = current.get()
    if line is None:
        await floor.turn_waits()
    elif not floor.open_for(line):
        line.refused = True
        raise Refused
