"""When the ears got a word wrong: guess it if the rest of the sentence makes it plain, ask about just that bit if it doesn't
(22 Dec 2026, Wells: "it tries to guess what I'm saying ... but it shouldn't guess ridiculous things, like if I said an alarm
for and then blah ... then it should say sorry, I didn't catch what time you said").

Three steps, cheapest first, none of which waits for anything:
1. `mend`: slips that can only be one thing where they are ("an alarm for heaven thirty" is seven thirty).
2. `gap`: the one detail a timer or alarm can't do without didn't come through. Asked for by name, never made up, and the
   answer is put into the sentence where the hole was (`fill`), so nothing has to be said twice.
3. `note`: anything else goes to Claude with the words the ears weren't sure of, to work out from what's being talked about.
The ears' own doubt catches only about one wrong word in seven, so it's a hint here and never the only test."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from . import intents

UNSURE = 0.5  # how sure the ears must be of a word: under this 1 right word in 200 is doubted (measured on the new ears)

_TIMED = re.compile(r"\b(?:alarm|timer|remind me|reminder|wake me)\b", re.I)
_LIKE_NUMBERS = {"heaven": "seven", "ate": "eight", "sex": "six", "sicks": "six", "tree": "three", "fife": "five",
                 "elven": "eleven", "nein": "nine", "tan": "ten", "won": "one", "free": "three"}
_THEN = r"(?=\s*(?:$|[.,!?]|thirty\b|fifteen\b|forty|o'?clock\b|[ap]\.?m\b|in the\b|tomorrow\b|tonight\b|minutes?\b|hours?\b|on\b|please\b))"
_SLIP = re.compile(rf"\b(at|for|past|to)\s+({'|'.join(_LIKE_NUMBERS)})\b{_THEN}", re.I)
_DASHED = re.compile(r"\b(5|10|20|25)\s?[-\u2013]\s?(1[0-2]|[1-9])\b(?!\s?[-\u2013:\d])(?!\s*(?:minutes?|mins?|hours?|seconds?))")

_DOTTED = re.compile(r"\b(1[0-2]|0?[1-9]|2[0-3])\.([0-5]\d)\b(?!\s*(?:minutes?|mins?|hours?|seconds?|percent|%))")

_NUMBERY = re.compile(r"\b(?:\d+(?::\d\d)?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|"
                      r"seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|half|quarter|noon|midnight|[ap]\.?m)\b", re.I)
_UNIT = re.compile(r"\b(?:minutes?|mins?|hours?|seconds?|secs?)\b", re.I)
_WHEN = (r"(?:today|tomorrow|tonight|(?:on |this |next |every )?(?:mon|tues|wednes|thurs|fri|satur|sun)days?|every (?:day|morning|weekday|"
         r"school day)|(?:in the |this )?(?:morning|afternoon|evening|night)|please)")
_ALARM_FOR = re.compile(r"^(?P<before>.*\b(?:alarm|wake me(?: up)?)\b(?:(?!\b(?:for|at)\b).)*?\b(?:for|at)\b)\s*(?P<bit>.*?)[\s.,!?]*$", re.I)
_TIMER_FOR = re.compile(r"^(?P<before>.*\btimer\b(?:(?!\bfor\b).)*?\bfor\b)\s*(?P<bit>.*?)[\s.,!?]*$", re.I)
# "An alarm for school", "a timer for the eggs": what it's for, not a time that was missed.
_WHAT_FOR = re.compile(r"^(?:me|us|my|the|a|an|his|her|our|when|school|work|football|rugby|tennis|training|practice|cricket|swimming|gym|"
                       r"dinner|lunch|breakfast|tea|dawn|sunrise|sunset|dusk|ages|bed|bedtime|homework|revision|church|pasta|pizza|eggs?|cooking|cleaning|\w+ing)\b", re.I)


def mend(text: str) -> str:
    """Slips in an alarm, timer or reminder that can only mean one thing."""
    if not text or not _TIMED.search(text):
        return text
    out = _SLIP.sub(lambda m: f"{m[1]} {_LIKE_NUMBERS[m[2].lower()]}", text)
    out = _DOTTED.sub(r"\1:\2", out)  # and "seven thirty" as "7.30", which was read as seven o'clock
    if not re.search(r"\b(?:between|from)\b", out, re.I):
        out = _DASHED.sub(r"\1 to \2", out)  # the ears write "ten to eight" as "10-8"
    return out


@dataclass
class Gap:
    """The detail that didn't come through, and the sentence either side of it."""
    kind: str  # "alarm", "timer" or "reminder"
    before: str
    after: str
    heard: str = ""

    @property
    def ask(self) -> str:
        if self.kind == "timer":
            return "Sorry, I didn't catch how long you said. How long for?"
        return "Sorry, I didn't catch what time you said. What time?"

    def fill(self, answer: str) -> str:
        said = re.sub(r"^\W*(?:(?:um+|uh+|er+m?|oh|no|i said|it was|it's|make it|for|at|about|around|yeah|sorry)\b[\s,]*)+", "",
                      intents.strip_wake(answer), flags=re.I).strip(" .!?")
        if self.kind == "timer" and re.fullmatch(r"[\w -]*(?:\d+|\w+)", said) and _NUMBERY.search(said) and not _UNIT.search(said):
            said += " " + (m[0] if (m := _UNIT.search(self.heard)) else "minutes")  # "fifteen", to "how long for?"
        return " ".join(f"{self.before} {said} {self.after}".split())

    @property
    def rest(self) -> str:
        """The request without the bit that wasn't heard, to keep until it's sorted out."""
        return " ".join((re.sub(r"\s+(?:for|at)$", "", self.before, flags=re.I) + " " + self.after).split())


def gap(text: str, unsure: "list[str] | tuple" = (), now: datetime | None = None) -> Gap | None:
    """Is the time (or how long) the bit that wasn't heard? None if it's all there, or it isn't that sort of request."""
    said = intents.strip_wake(text or "").strip()
    if not _TIMED.search(said) or not intents.told_to("alarm", said) or re.search(
            r"\b(?:cancel|delete|remove|turn off|stop|change|move|how long|left|which|list|don'?t)\b", said, re.I):
        return None
    now = now or datetime.now()
    kind = "timer" if re.search(r"\btimer\b", said, re.I) else "reminder" if re.search(r"\bremind", said, re.I) else "alarm"
    it = intents.match(said, now, {})
    if it is not None and it.name in ("alarm", "alarm_in", "timer", "reminder"):
        # Understood, but was the time itself a guess by the ears? A wrong alarm is worse than one more question.
        doubted = [w for w in unsure if _NUMBERY.fullmatch(w)]
        if not doubted:
            return None
        spots = [m for m in _NUMBERY.finditer(said)]
        if not spots or not any(m.group().lower() == w.lower() for m in spots for w in doubted):
            return None
        first, last = spots[0], spots[-1]
        end = re.compile(r"\s*(?:o'?clock|minutes?|mins?|hours?|seconds?)\b", re.I).match(said, last.end())
        between = re.compile(r"\b(?:to|about|and|called)\b(?! (?:\d|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|half))", re.I)
        if any(m.start() < last.start() for m in between.finditer(said, first.end())):
            return None  # numbers in different parts of the sentence: don't cut a hole across it
        return Gap(kind, said[:first.start()].strip(), said[end.end() if end else last.end():].strip(" .!?"),
                   said[first.start():end.end() if end else last.end()])
    if kind == "reminder":
        return None  # Claude knows what's missing from those, and asks
    m = (_TIMER_FOR if kind == "timer" else _ALARM_FOR).match(said)
    if not m:
        return None
    bit, after = m["bit"], ""
    tail = re.search(rf"(?:^|\s+)(?P<when>{_WHEN}(?:\s+{_WHEN})*)$", bit, re.I)
    if tail:
        bit, after = bit[:tail.start()].strip(" ,"), tail["when"]
        if not bit:
            return None  # "an alarm for tomorrow": no time was said, so "what time?" is the question
    if len(bit.split()) > 4 or (bit and (_WHAT_FOR.match(bit) or re.search(r"\b(?:and|then|but|because)\b", bit, re.I))):
        return None
    return Gap(kind, m["before"].strip(), re.sub(r"\s*\bplease\b", "", after), bit)


def note(text: str, unsure: "list[str] | tuple" = ()) -> str:
    """For Claude, only when the ears had doubts."""
    said = {w.lower() for w in re.findall(r"[A-Za-z0-9']+", text or "")}
    words = [w for w in dict.fromkeys(unsure or ()) if len(w) > 2 and w.lower() in said][:4]
    if not words:
        return ""
    return ("\nThe ears weren't sure of: " + ", ".join(f'"{w}"' for w in words) + ". Work out what was really said from how it sounds, the "
            "rest of the sentence and what you've been talking about, and go with that if it's plain. If it's a time, a number, a "
            "name or a place and nothing makes it plain, never make one up: say sorry and which bit you missed (\"Sorry, I didn't "
            "catch what time you said.\"), not the whole thing again.")
