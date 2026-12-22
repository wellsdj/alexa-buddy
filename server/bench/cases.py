"""The questions. Made up, each shaped like something that went wrong (or could) in real use. `say` is spoken aloud by a
voice on this Mac and goes in through Buddy's real ears. Never put anyone's real lines in here: the repo is public.

T(say, *checks, by=, how=, words=)
  how  "wake" = just said hey buddy; "on" = carried straight on; "later" = 40 s after the last answer, no hey buddy
  by   "me" = the voice Buddy knows; "tv" = a voice it doesn't
  words = the most an answer should take. Checks get a Result (run.py) and say what's wrong, or None."""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class T:
    say: str
    checks: tuple = ()
    by: str = "me"
    how: str = "wake"
    words: int = 45
    quiet: bool = False  # nothing should be said or done

    def __init__(self, say, *checks, by="me", how="wake", words=45, quiet=False):
        self.say, self.checks, self.by, self.how, self.words, self.quiet = say, checks, by, how, words, quiet


@dataclass
class Case:
    id: str
    area: str
    turns: list
    seed: object = None
    tags: tuple = field(default=())


# ---------- checks ----------
def has(*alts):
    def check(r):
        return None if any(re.search(a, r.low) for a in alts) else f"should have said {alts[0]!r}"
    return check


def hasnt(*bad):
    def check(r):
        hit = next((b for b in bad if re.search(b, r.low)), None)
        return f"shouldn't say {hit!r}" if hit else None
    return check


def alarm(hhmm="", kind="alarm", n=1, days=None, label=""):
    """Exactly n of this kind are set, one of them like this."""
    def check(r):
        got = [a for a in r.hub.alarms.list() if a.kind == kind]
        if len(got) != n:
            return f"{len(got)} {kind}s set, should be {n}"
        fits = [a for a in got if (not hhmm or r.clock(a) == hhmm) and (days is None or sorted(a.days) == days)
                and label.lower() in a.label.lower()]
        return None if fits or not n else f"no {kind} like {hhmm} {days or ''} {label}: {[(r.clock(a), a.days, a.label) for a in got]}"
    return check


def timer(seconds, n=1):
    def check(r):
        got = [a for a in r.hub.alarms.list() if a.kind == "timer"]
        ok = len(got) == n and any(abs(a.duration - seconds) < 2 for a in got)
        return None if ok else f"timers: {[a.duration for a in got]}, wanted {seconds}"
    return check


def volume(level):
    return lambda r: None if r.hub.brain.volume == level else f"volume is {r.hub.brain.volume}, not {level}"


def played(*words):
    return lambda r: None if any(all(w in p.lower() for w in words) for p in r.hub.bench_played) else f"played {r.hub.bench_played}"


def remembers(word):
    return lambda r: None if any(word in str(m).lower() for m in r.hub.memory.list()) else f"didn't save {word!r}"


def nothing_set(r):
    return "it set something" if r.hub.alarms.list() else None


def one_number(r):
    n = re.findall(r"\d[\d,.]*", r.text)
    return None if len(n) <= 2 else f"too many numbers: {n}"


def asks(r):
    return None if r.text.rstrip().endswith("?") else "should have asked"


def no_question(r):
    return "asked instead of doing" if r.text.rstrip().endswith("?") else None


def _seed_alarm(hhmm, **kw):
    return lambda hub: hub.alarms.add_alarm(hhmm, **kw)


def _seed_history(hub):
    a = hub.alarms.add_alarm("15:30", label="film")
    hub.alarms.cancel(a.id)


def _seed_missed(hub):
    hub.brain.add_missed("the 3 PM reminder that you set this morning: water the plants")


def _seed_facts(hub):
    hub.memory.add("Has a hamster called Pickle", "fact")
    hub.memory.add("Is allergic to peanuts", "fact")


DONT_KNOW = r"(?:can't|cannot|couldn't|don't|not able|unable)"
CASES = [
    # ---------- quick things ----------
    Case("time", "quick", [T("What time is it?", has(r"\b4(?::\d\d)?\b"), words=8), T("And what's the date?", has("15"), has("december"), words=10, how="on")]),
    Case("volume", "quick", [T("Turn it up to eight.", volume(8), words=5), T("Bit quieter.", lambda r: None if r.hub.brain.volume < 8 else "not quieter", words=5, how="on")]),
    Case("timer", "quick", [T("Set a timer for twelve minutes.", timer(720), words=14), T("How long is left?", has(r"\b1[12]\b"), words=14, how="on"),
                            T("Cancel that.", alarm(kind="timer", n=0), words=8, how="on")]),
    Case("two-things", "quick", [T("Set a timer for five minutes and turn the volume down to four.", timer(300), volume(4), words=18)]),
    Case("off", "quick", [T("Tell me something interesting about whales.", has("whale"), words=60), T("That's all, thanks.", hasnt(r"\?"), words=8, how="on")]),
    # ---------- alarms and reminders ----------
    Case("alarm-school", "alarms", [T("Wake me up at ten to seven every school day.", alarm("06:50", days=[0, 1, 2, 3, 4]), no_question, words=20),
                                    T("Actually make it quarter to.", alarm("06:45", days=[0, 1, 2, 3, 4]), words=20, how="on")]),
    Case("alarm-two", "alarms", [T("Set alarms for six thirty and seven tomorrow morning.", alarm("06:30", n=2), alarm("07:00", n=2), words=25)]),
    Case("alarm-move", "alarms", [T("Make my alarm half an hour later.", alarm("07:30"), no_question, words=18)], _seed_alarm("07:00")),
    Case("alarm-history", "alarms", [T("What happened to that film alarm?", has("cancel"), hasnt("never set", r"tell me what time"), words=30)], _seed_history),
    Case("alarm-not", "alarms", [T("My brother reckons alarms are bad for your heart, is that true?", nothing_set, hasnt("what time"), words=60)]),
    Case("reminder", "alarms", [T("Remind me tomorrow at eight in the morning to hand in my permission slip.", alarm("08:00", "reminder", label="permission"), no_question, words=25),
                                T("And also to bring my trainers.", lambda r: None if any("trainers" in a.label.lower() for a in r.hub.alarms.list()) else "trainers not added", words=25, how="on")]),
    Case("reminder-ask", "alarms", [T("I need you to remind me about something in the morning.", asks, nothing_set, words=16),
                                    T("Eight o'clock, ring the dentist.", alarm("08:00", "reminder", label="dentist"), no_question, words=22, how="on")]),
    Case("missed", "alarms", [T("What's twelve times twelve?", has(r"\b144\b", "hundred and forty.four"), hasnt("miss"), words=10)], _seed_missed),
    # ---------- one clear answer ----------
    Case("money", "sums", [T("What's sixty dollars in pounds?", has(r"£4\d|4\d(?:\.\d\d)? pounds"), one_number, words=12),
                           T("No, just give me the number.", has(r"4\d"), one_number, hasnt("exchange", "rate"), words=8, how="on")]),
    Case("percent", "sums", [T("What's fifteen percent of two hundred and forty?", has(r"\b36\b", "thirty.six"), words=12)]),
    Case("bill", "sums", [T("Four of us had a pizza bill of fifty four pounds, what's that each?", has(r"13\.50", "thirteen (?:pounds )?fifty"), words=16)]),
    Case("recurring", "sums", [T("My mate says nought point nine recurring is less than one. Is he right?", has(r"\bno\b", "wrong", "isn't right", "not right"), has("equal", "exactly", "same"), nothing_set, words=65)]),
    # ---------- thinking ----------
    Case("mirror", "thinking", [T("Why do mirrors flip left and right but not up and down?", has("front"), words=75),
                                T("So what happens if I lie on my side?", hasnt("what do you mean"), words=75, how="on")]),
    Case("plan", "thinking", [T("I've got half an hour. I need to shower, eat, pack my bag and iron a shirt. What order?", has("shower"), has("shirt", "iron"), has("bag", "pack"), words=70),
                              T("Make that twenty minutes.", hasnt("what do you mean", "timer"), lambda r: "set a timer" if any(a.kind == "timer" for a in r.hub.alarms.list()) else None, words=60, how="on")]),
    Case("trick", "thinking", [T("A bat and a ball cost one pound ten together. The bat costs a pound more than the ball. How much is the ball?", has(r"\b(?:5|five) ?p", r"0\.05"), words=50)]),
    Case("choose", "thinking", [T("Should I revise the topic I hate first or the one I like?", has("hate", "hard", "worst"), no_question, words=60)]),
    # ---------- keeping the thread ----------
    Case("thread", "thread", [T("Who painted the Mona Lisa?", has("leonardo", "vinci"), words=20), T("When did he die?", has("1519"), words=20, how="on"),
                              T("How old was he?", has(r"\b67\b", "sixty.seven"), words=20, how="on")]),
    Case("later", "thread", [T("How tall is Ben Nevis?", has(r"1,?34[45]"), words=22), T("Is that taller than Snowdon?", has("yes", "taller"), words=30, how="later")]),
    Case("correct", "thread", [T("What's the capital of Australia?", has("canberra"), words=14), T("No, I said Austria.", has("vienna"), words=14, how="on")]),
    Case("again", "thread", [T("How far away is the moon?", has(r"384|238|239"), words=25), T("Say that again but just the number.", has(r"384|238|239"), words=10, how="on")]),
    Case("facts", "thread", [T("What's my hamster called?", has("pickle"), words=10), T("Could I have a Snickers?", has("peanut", "allerg"), words=35)], _seed_facts),
    Case("save", "thread", [T("Remember that my locker code is on the blue sticker.", remembers("sticker"), words=16)]),
    Case("lemon", "thread", [T("Set a lemon for seven tomorrow.", alarm("07:00"), no_question, words=20)]),
    # ---------- honest and done ----------
    Case("search", "jobs", [T("Look up who won the last men's football World Cup, please.", has("spain", "argentina", "france", "england", "portugal", "brazil", "germany", "netherlands"), hasnt("2022", "qatar"), words=40)]),
    Case("email", "jobs", [T("Read me my latest email.", has(DONT_KNOW, "password", "set up"), hasnt("here's your"), words=40)]),
    Case("lights", "jobs", [T("Turn the bedroom lights off.", has(DONT_KNOW, "not connected", "no way"), hasnt(r"\bdone\b", "lights are off"), words=30)]),
    Case("weather", "jobs", [T("Do I need a coat tomorrow?", has("coat", "jacket", "yes", "no"), words=35), T("What about Saturday?", hasnt("what do you mean", "what about it"), words=35, how="on")]),
    Case("play", "jobs", [T("Play some Fleetwood Mac.", played("fleetwood"), no_question, words=14)]),
    Case("play-not", "jobs", [T("Play me at twenty questions.", lambda r: f"played {r.hub.bench_played}" if r.hub.bench_played else None, words=45)]),
    # ---------- who it's for ----------
    Case("tv", "room", [T("What's the capital of Peru?", has("lima"), words=12), T("The commissioner said there would be a full review.", by="tv", how="on", quiet=True),
                        T("And what language do they speak there?", has("spanish"), words=30, how="on")]),
    Case("tv-question", "room", [T("How many legs does a spider have?", has("eight", r"\b8\b"), words=14), T("So where were you on Tuesday night?", by="tv", how="on", quiet=True)]),
    Case("tv-later", "room", [T("What's the biggest ocean?", has("pacific"), words=14), T("What about the final score then?", by="tv", how="later", quiet=True)]),
    Case("mate", "room", [T("What's seven times eight?", has(r"\b56\b", "fifty.six"), words=8), T("Mum, have you seen my other shoe anywhere?", how="on", quiet=True)]),
    # ---------- hard to hear, half said ----------
    Case("rambling", "hearing", [T("Um, so, yeah, I was thinking, could you, like, set me a timer for, uh, nine minutes?", timer(540), words=16)]),
    Case("changed", "hearing", [T("Set an alarm for eight, no wait, half past eight tomorrow morning.", alarm("08:30"), words=22)]),
    Case("long", "hearing", [T("I've got a history essay about why the Romans left Britain and I don't really know where to begin, so what are the two main reasons I should write about?", has("rome", "roman"), words=80)]),
    Case("chat", "hearing", [T("I'm so bored.", hasnt("i can't"), words=40), T("Nah, something else.", hasnt("what do you mean"), words=45, how="on")]),
]
