"""What he asked for and hasn't got yet, so that a task is never lost to a distraction (the intelligence phase, 22 Dec 2026).

"Wake me up tomorrow." "What time?" "Hang on, what's the capital of Peru?" "Lima." and that was the end of the alarm: a
question of Buddy's lasted exactly one line. Now the request stays here until the right tool has really done it, he says
never mind, or half an hour goes by. When something else has been answered, Buddy comes back to it: "Now, that alarm. What
time?" Twice at the most: being nagged is worse than being forgotten.

Nothing here asks Claude anything or makes an answer wait. In memory only."""
from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field

from . import closers, intents
from .listening import plainly_a_request

KEEP_S = 30 * 60
TIMES = 2            # how often it comes back by itself
AGAIN_AFTER_S = 60   # and not twice in the same minute
MOST = 3

# What kind of task it is, what does it (tools, and built-in rules), and what to call it out loud.
_TIMED = {"set_alarm", "set_timer", "set_reminder", "change_alarm", "schedule_check", "cancel_alarm",
          "alarm", "alarm_in", "timer", "reminder", "alarm_cancel_all", "cancel_that"}
KINDS: list[tuple[str, str, set[str]]] = [
    ("reminder", r"\bremind(?:er)?\b", _TIMED),
    ("timer", r"\btimer\b", _TIMED),
    ("alarm", r"\b(?:alarm|wake me)\b", _TIMED),
    ("message", r"\b(?:text|message|ring|phone|call|e-?mail|facetime)\b", {"contact_someone", "calling", "send"}),
    ("list", r"\b(?:add|put|write|note)\b.*\b(?:list|notes?|down|page|calendar)\b", {"notes", "progress", "checkup", "remember", "project"}),
    ("music", r"\b(?:play|queue|put (?:on|some)|put .{2,40} on|song|playlist|album|spotify|shuffle|loop)\b", {"music", "go_online"}),
    ("booking", r"\b(?:book|order|buy|reserve)\b", {"go_online", "job", "online_job"}),
    ("search", r"\b(?:look up|look into|search|find (?:me|out)|check|research)\b",
     {"web_search", "go_online", "job", "in_background", "school", "journey", "stocks", "schedule_check", "files", "past_chats", "get_weather"}),
]
CALLED = {"reminder": "that reminder", "timer": "that timer", "alarm": "that alarm", "message": "that message", "list": "that note",
          "music": "that music", "booking": "that booking", "search": "what you wanted looked up"}

_ASKED_TO = re.compile(r"\b(?:can you|could you|will you|would you|i want you to|i need you to|i'd like you to|i want to|i'd like to|please|let's)\b", re.I)
# "What's a good alarm sound?", "Did my alarm go off?": about one, not asking for one.
_ABOUT = re.compile(r"^(?:(?:so|and|but|um+|uh+|er+m?|well|okay|ok|right|hey|buddy)\b[\s,]*)*(?:what|what's|who|who's|why|how|when|where|which|is|are|was|were|do|does|"
                    r"did|has|have|had|should|my \w+ (?:says|said|reckons|thinks))\b", re.I)
NEVER_MIND = re.compile(r"\b(?:never ?mind|forget (?:it|that|about (?:it|that))|don'?t (?:bother|worry(?: about (?:it|that))?)|doesn'?t matter|leave it|scrap (?:that|it)|"
                        r"cancel (?:that|it)|not any ?more|i don'?t (?:want|need) (?:it|that|one)|no need)\b", re.I)
_NO = re.compile(r"^\W*(?:no|nah|nope|no thanks?(?: you)?|not now|no,? (?:it'?s|that'?s) (?:fine|okay|ok|alright))\W*(?:thanks?|buddy)?\W*$", re.I)
_LATER = re.compile(r"\b(?:hold on|hang on|one (?:sec|second|minute|moment)|wait|give me a (?:sec|second|minute|moment)|in a (?:sec|second|minute|bit)|later)\b", re.I)
_END = {"off", "stop", "thanks", "quiet_mode", "not_for_you", "snooze", "error", "llm_error", "empty", "stray", "wake_only", "never_mind"}


def kind_of(text: str) -> str:
    """The kind of task this line asks for, or "" if it's a chat or a question."""
    said = intents.strip_wake(text or "").strip()
    asked = bool(_ASKED_TO.search(said))
    if len(said.split()) < 2 or not (asked or (plainly_a_request(said) and not _ABOUT.match(said))):
        return ""  # ("Eight o'clock, ring the dentist" answers Buddy's question: it isn't a phone call)
    for kind, words, _ in KINDS:
        if re.search(words, said, re.I) and (kind != "music" or not intents._NOT_A_SONG.search(intents._norm(said))):
            return kind
    return ""


@dataclass
class Want:
    said: str               # what he asked, in his words
    asked: str              # what Buddy needs to know ("" when he was cut off before it was done)
    kind: str
    t: float = field(default_factory=time.time)
    back: int = 0           # how many times it has come back
    back_at: float = 0.0
    pending: dict | None = None  # the built-in question that was open (a text waiting for a yes)

    def done_by(self, did: set[str]) -> bool:
        return any(did & tools for kind, _, tools in KINDS if kind == self.kind)


class Wanted:
    def __init__(self):
        self.open: list[Want] = []
        self._before: list[Want] = []

    def _tidy(self) -> None:
        self.open = [w for w in self.open if time.time() - w.t < KEEP_S][-MOST:]

    # ---------- after each answer ----------
    def after(self, text: str, reply_text: str, intent: str, did: set[str], pending: dict | None = None) -> None:
        """A turn is over: is something done, dropped, or newly waiting? did: the tools that ran and the rule that answered."""
        self._before = [Want(**vars(w)) for w in self.open]  # (in case it turns out it wasn't said to Buddy)
        self._tidy()
        asks = closers.asks(reply_text or "")
        if self.open and (NEVER_MIND.search(text) or (_NO.match(text) and not asks)):
            self.open.pop()
            return
        if intent == "off":
            self.open = []
            return
        kind = kind_of(text)
        if did and not asks:  # (a tool that ends in a question, "Send it?", isn't done yet)
            self.open = [w for w in self.open if not w.done_by(did)]
            return
        if not asks or intent in _END:
            return
        question = closers.last_sentence(reply_text)
        same = next((w for w in reversed(self.open) if w.kind == kind), None) if kind else (self.open[-1] if self.open and not _ABOUT.match(text) else None)
        if same is not None:  # still sorting out the same thing: remember the newest question
            same.asked, same.pending = question, pending
            if kind and len(text.split()) > 3:
                same.said = text
        elif kind:
            self.open.append(Want(text, question, kind, pending=pending))
        self._tidy()

    def cut_off(self, text: str, did: set[str]) -> None:
        """He was asking for something and it was stopped before it was done."""
        kind = kind_of(text)
        if kind and not did and not NEVER_MIND.search(text):
            self.open = [w for w in self.open if w.kind != kind] + [Want(text, "", kind)]
            self._tidy()

    def undo(self) -> None:
        """That turn wasn't said to Buddy after all."""
        self.open = self._before

    # ---------- coming back to it ----------
    def due(self, text: str, reply_text: str, intent: str) -> "Want | None":
        """Something else has just been answered: the thing to come back to now, if any."""
        self._tidy()
        if intent in _END or closers.asks(reply_text or "") or not (reply_text or "").strip() or _LATER.search(text):
            return None
        for w in reversed(self.open):
            if w.back < TIMES and time.time() - w.back_at > AGAIN_AFTER_S and w.said != text:
                return w
        return None

    def line(self, w: Want) -> str:
        """The words for it, said once it's really about to be said."""
        w.back += 1
        w.back_at = time.time()
        if not w.asked:
            return f'Before that, you said: "{w.said.strip().rstrip(".!?")}". Still want it?'
        return f"{random.choice(['Now, ', 'Back to ', 'Right, '])}{CALLED[w.kind]}. {w.asked}"

    def still(self, w: Want) -> bool:
        return w in self.open

    # ---------- what Claude is told ----------
    def context(self) -> str:
        """One line for Claude, only when something is open. No times in it: the head start must ask the very same thing."""
        self._tidy()
        if not self.open:
            return ""
        rows = "; ".join(f'they asked "{w.said[:200]}"' + (f' and you asked "{w.asked[:120]}"' if w.asked else " and it was cut off before it was done")
                         for w in self.open)
        return ("\nWanted and not done yet (this matters more than any joke or chat): " + rows + ". If their new line gives the missing "
                "bit, or enough for a sensible guess, do it now with the tool, using everything said so far: don't check the day or ask "
                "again. If the new line is about something else, just answer that: you'll be brought back to this straight after, so don't "
                "mention it. If they ask what they wanted, this is it.")
