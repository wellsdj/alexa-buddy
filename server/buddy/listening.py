"""Is this sentence for Buddy?

While Buddy is on it transcribes everything said near the desk unit (transcribed on this computer), and
uses simple phrase rules to decide whether each sentence is meant for Buddy. So "let me ask you a
question" works without a wake word, while "my buddy Dave said..." or a chat between other people
is ignored.

The unclear cases go to a quick Claude check (addressed()): "hey buddy" said in the middle of a sentence (talking
*about* Buddy, Dec 2026: "make it only answer when I really say hey buddy" got answered), and what's said while
Buddy waits for a reply after speaking (stray words or talking to someone else got answered).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

from . import intents
from .config import Settings

log = logging.getLogger("buddy.listening")

# Phrases that are clearly aimed at Buddy.
DIRECT = re.compile(
    r"^\W*((hey|ok|okay|hi)\W+)?buddy\b|\blet me ask you\b|\b(a )?(quick )?question for you\b|"
    r"\bcan i ask you\b|\bare you (there|listening|awake)\b", re.I)


ADDRESSED_PROMPT = """You decide whether a sentence heard by a voice assistant called {name} was said TO it.
{name} sits in {user}'s bedroom and hears everything said nearby, including {user} talking to other people, on the
phone, to another computer, or about {name}.
For {name}: a question or request for it, a reply to what it just said or asked (even a short or odd-sounding
one: speech recognition mishears), or "stop"/"thanks"/"off" to it.
Not for {name}: talking to someone else, talking ABOUT {name} or how it works (e.g. "make it only answer when I say
hey buddy"), reading or dictating something out, or anything unrelated to the conversation with no request in it.
Starting with "hey buddy" doesn't settle it: people call friends "buddy" too. If the rest is plainly said to a person
(their trip, their news, "you went to Barcelona?"), it's not for {name}. A comment on how {name} answered or should
answer ("a bit less excited", "shorter", "just say hi") IS for {name}.
If it answers {name}'s last question, or asks or tells {name} something that follows from the conversation, it's for
{name}. People talk to each other in this room (children, pets, getting ready): if {name} asked nothing and it could
just as well be said to a person there, say false. Staying quiet is better than butting in.
Watch for another person in the room: the conversation may show someone else talking (a question to {user} and
their answer, "are you dog walking today? yes I am", a mum or friend). Then short remarks that don't answer {name}'s
question or ask it anything ("okay, I know", "what's up?", "yeah in a minute") are for that person, not {name}.
Reply with JSON only: {{"for_buddy": true}} or {{"for_buddy": false}}."""


class ContextJudge:
    def __init__(self, settings: Settings, llm=None):
        self.settings = settings
        self.llm = llm  # for the unclear cases; None = phrase rules only
        self.conversation = lambda: []  # the hub sets this: the last few lines of the conversation with Buddy
        self.heard: deque = deque(maxlen=8)  # (time, text) said near Buddy, oldest first
        self.last_how = ""

    def hear(self, text: str) -> None:
        if self.heard and self.heard[-1][1] == text and time.time() - self.heard[-1][0] < 10:
            return  # (checked early and again at the end: the same line, once)
        self.heard.append((time.time(), text))

    def recent(self, now: float, window_s: float = 90.0) -> list[str]:
        return [t for ts, t in self.heard if now - ts < window_s]

    async def is_for_buddy(self, text: str, mentioned: bool = False, last_reply: str = "",
                           since_reply_s: float = 1e9) -> bool:
        """mentioned: the wake word fired somewhere in this sentence."""
        t = text.strip()
        if not t:
            return False
        if intents.about_buddy(t):
            return self._verdict(await self.addressed(t, last_reply, since_reply_s) is True, "checked: starts with its name")
        if intents.has_wake(t) or (mentioned and intents.wake_heard(t) and _wake_near_start(t)):
            # "Hey buddy" starting the sentence (even with the radio or someone talking just before): it's for Buddy.
            return self._verdict(True, "hey buddy")
        if mentioned and intents.wake_heard(t):
            # "Hey buddy" in the middle of a sentence: often it's being talked about, not to.
            verdict = await self.addressed(t, last_reply, since_reply_s)
            if verdict is not None:
                return self._verdict(verdict, "checked: hey buddy mid-sentence")
            return self._verdict(len(t.split()) <= 12, "hey buddy mid-sentence (short)")
        if since_reply_s < 60 and intents.is_off(intents.strip_wake(t)):
            return self._verdict(True, "told Buddy to go off soon after it spoke")
        if since_reply_s < 8 and intents.match(intents.strip_wake(t), _now(self.settings)) is not None:
            return self._verdict(True, "a quick command right after Buddy spoke")
        return self._verdict(bool(DIRECT.search(t)), "phrase rules")

    async def addressed(self, text: str, last_reply: str = "", since_reply_s: float = 1e9,
                        quick: bool = False) -> bool | None:
        """Ask Claude whether it was said to Buddy. None if it can't tell in time (no key, slow, error)."""
        if not self.llm or not getattr(self.llm, "ready", lambda: True)():
            return None
        name = self.settings["assistant_name"] or "Buddy"
        user = self.settings["user_name"] or "the user"
        before = self.recent(time.time())[-4:-1]
        lines = []
        convo = self.conversation() if since_reply_s < 600 else []
        if convo:
            lines.append("The conversation with " + name + " so far:\n" + "\n".join(convo))
        elif last_reply and since_reply_s < 120:
            lines.append(f'{name} just said: "{last_reply[:300]}"')
        if before:
            lines.append("Said nearby just before: " + " / ".join(f'"{b[:120]}"' for b in before))
        lines.append(f'The sentence: "{text[:500]}"')
        msgs = [{"role": "system", "content": ADDRESSED_PROMPT.format(name=name, user=user)},
                {"role": "user", "content": "\n".join(lines)}]
        try:
            res = await asyncio.wait_for(self.llm.chat(msgs, tier="fast" if quick else "judge", json_mode=True, max_tokens=30,
                                                      kind="check"), timeout=3.5)
            m = re.search(r"\{.*\}", res.content or "", re.S)
            value = json.loads(m.group(0)).get("for_buddy") if m else None
        except Exception as e:  # noqa: BLE001 - never lose a turn over this check
            log.info("for-Buddy check skipped: %s", e)
            return None
        return value if isinstance(value, bool) else None

    def _verdict(self, value: bool, how: str) -> bool:
        self.last_how = how
        return value


# Starts like something you'd only say to Buddy after "hey buddy": a question or an instruction, not news for a friend.
_REQUEST = re.compile(
    r"^\W*(?:(?:um+|uh+|er+m?|so|okay|ok|right|well|yeah|no|and|also|thanks|thank you|please|sorry|hello|hi)\b\W*)*"
    r"(?:who|what|what's|whats|when|when's|where|where's|which|why|how|is|are|was|were|does|do|did|can|could|will|would|"
    r"have|has|tell|set|play|turn|put|make|add|remind|text|email|call|message|check|find|look|book|show|start|stop|"
    r"cancel|change|go|give|read|write|remember|forget|open|search|pause|skip|wake|say|let me ask|"
    r"i want you to|i need you to|i'd like you to|i would like you to|i asked you|i said)\b", re.I)
# Words a sentence can't end on, whatever the punctuation says: there's more coming.
_MORE_COMING = re.compile(r"\b(and|but|or|so|because|if|to|the|a|an|of|for|with|at|in|on|my|your|um+|uh+|er+m?|like|"
                          r"that|about|is|are|was|then)\W*$", re.I)


_TRAILING = re.compile(r"\b(and|but|or|so|because|if|the|a|an|um+|uh+|er+m?)\W*$", re.I)  # (a question can end on "to")


_DANGLING = re.compile(r"\b(?:to|the|a|an|my|your|and|or|but|so|of|for|with|in|at|because|if|um+|uh+|er+m?)\W*$", re.I)


# "Make it quarter to" is all of it: he was kept waiting 1.8 s for an hour that wasn't coming (22 Dec 2026).
_CLOCK_TO = re.compile(r"\bquarter to$|\b(?:make it|at) (?:five|ten|twenty(?:[ -]five)?) to$", re.I)


def trails_off(text: str) -> bool:
    """Words that stop on a word no sentence ends on ("remind me to call my"). The ears put a full stop or question mark
    on a sentence that sounds finished, so a trailing joining word with no mark means there's more coming (Plan S 2e)."""
    t = intents.strip_wake((text or "").strip()).strip()
    if not t or t[-1] in ".?!" or len(t.split()) < 2 or intents.is_off(t):
        return False
    return bool(_DANGLING.search(t)) and not _CLOCK_TO.search(t)


# "...so what's that each?", "My mate says X. Is he right?": the asking comes at the end.
_ENDS_ASKING = re.compile(r"(?:^|[.,;!?]\s*|\b(?:so|and|but|pounds|pence|minutes|hours)\s+)(?:what|what's|whats|how|which|why|when|where|who|"
                          r"is (?:he|she|it|that|this)|are (?:they|those)|should i|can you|could you)\b[^.?!]*\?$", re.I)


def plainly_a_request(text: str) -> bool:
    """After "hey buddy": a question or an instruction. No need to ask Claude whether it was meant for Buddy."""
    return bool(_REQUEST.match(text.strip()))


def ends_asking(text: str) -> bool:
    """A story that ends in a question ("Four of us had a 54 pound bill, what's that each?")."""
    return bool(_ENDS_ASKING.search(text.strip()))


def finished(text: str, asked: bool = False) -> bool:
    """Is this plainly a whole question or command, so there's no need to wait out the full pause before answering?
    asked: Buddy had just asked something, so a plain answer is finished too. The ears put a question mark or full
    stop on a sentence that sounds complete, and leave it off one that trails away ("Remind me to")."""
    t = intents.strip_wake(text.strip()).strip()
    if not t or (_TRAILING if t[-1] == "?" else _MORE_COMING).search(t):
        return False
    if intents.is_off(t):
        return True
    if asked and t[-1] in ".!" and looks_like_answer(t):
        return True
    if t[-1] == "?":
        return len(t.split()) >= 3
    return t[-1] == "." and len(t.split()) >= 3 and bool(_COMMAND.match(t))


_COMMAND = re.compile(r"^\W*(?:(?:okay|ok|please|right|so|now)\b\W*)*(?:can you|could you|set|play|turn|stop|pause|skip|"
                      r"volume|cancel|start|go to)\b", re.I)
_YES_NO = re.compile(r"^\W*(yes|yeah|yep|yup|no|nope|nah|sure|ok(ay)?|please|go on|go ahead|do it|thanks|"
                     r"thank you|cheers|definitely|of course|not now|maybe)\b", re.I)


_ANSWERISH = re.compile(r"\d|\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|half|quarter|"
                        r"o'?clock|am|pm|noon|midnight|morning|evening|tonight|tomorrow|weekdays?|"
                        r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", re.I)


def looks_like_answer(text: str) -> bool:
    """Plainly an answer to a question Buddy just asked: yes/no, a time, a day, or a single word."""
    t = text.strip()
    return bool(_YES_NO.match(t) and len(t.split()) <= 2) or bool(_ANSWERISH.search(t)) or len(t.split()) <= 1


def _wake_near_start(text: str) -> bool:
    """"Hey buddy" within the first few words (after an "um" or "right," say), not mid-sentence."""
    m = intents.WAKE_ANYWHERE.search(text)
    return bool(m) and len(text[:m.start()].split()) <= 2


def _now(settings: Settings) -> datetime:
    return datetime.now(ZoneInfo(settings["timezone"]))

