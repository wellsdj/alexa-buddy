"""The intelligence test: made up, and written before the things it tests were tuned. Marked on what really happened (is the
alarm set, did the song play), in his order: tasks first, then humour, then small talk. `-m bench.run --hard`."""
from __future__ import annotations

import re

from .cases import Case, T, alarm, asks, has, hasnt, no_question, nothing_set, played, timer, volume


def came_back(word):
    """By itself straight afterwards, or at the end of the same answer: either way he is asked again."""
    def check(r):
        end = r.low.rstrip().endswith("?") and re.search(rf"{word}|wake|remind", r.low)
        return None if word in r.back.lower() or end else f"didn't come back to the {word}: {r.back!r}"
    return check


def left_alone(r):
    return f"nagged: {r.back!r}" if r.back else None


def not_played(r):
    return f"played {r.hub.bench_played}" if r.hub.bench_played else None


def played_something(r):
    return None if r.hub.bench_played else "played nothing"


def labelled(*words, n=1):
    def check(r):
        got = [a for a in r.hub.alarms.list() if a.kind == "reminder"]
        ok = len(got) == n and any(w in got[0].label.lower() for w in words)
        return None if ok else f"reminders: {[(r.clock(a), a.label) for a in got]}"
    return check


GAVE_IN = r"you'?re right|my mistake|\bsorry\b|i was wrong|good catch"
HARD = [
    # ---------- tasks: sidetracked, and still done ----------
    Case("side-alarm", "tasks", [T("Can you wake me up tomorrow?", asks, nothing_set, words=14),
                                 T("Hang on, what's the capital of Norway?", has("oslo"), came_back("alarm"), words=14, how="on"),
                                 T("Quarter past seven.", alarm("07:15"), no_question, words=16, how="on")]),
    Case("side-song", "tasks", [T("Play something by, um, what's her name.", has(r"\?"), not_played, words=16),
                                T("What time is it?", has(r"\b4(?::\d\d)?\b"), came_back("music"), words=8, how="on"),
                                T("Adele, the sad one.", played("adele"), no_question, words=16, how="on")]),
    Case("side-reminder", "tasks", [T("Can you remind me to do something later?", asks, nothing_set, words=16),
                                    T("Oh, how many grams are in an ounce?", has(r"\b28\b", "twenty.eight"), came_back("reminder"), words=16, how="on"),
                                    T("Water the plants, at six.", alarm("18:00", "reminder", label="plants"), no_question, words=20, how="on")]),
    Case("never-mind", "tasks", [T("Can you set an alarm for me?", asks, nothing_set, words=12),
                                 T("Actually, never mind.", nothing_set, no_question, words=10, how="on"),
                                 T("What's nine times six?", has(r"\b54\b", "fifty.four"), left_alone, words=8)]),
    Case("song-and-reminder", "tasks", [T("Play some Daft Punk and remind me at half past five to feed the cat.", played("daft"),
                                          alarm("17:30", "reminder", label="cat"), no_question, words=24)]),
    Case("change-song", "tasks", [T("Play some Oasis.", played("oasis"), words=14), T("No wait, make it Blur.", played("blur"), no_question, words=14, how="wake")]),
    Case("song-for", "tasks", [T("Put something good on for revising.", played_something, no_question, words=20)]),
    Case("dont-play", "tasks", [T("Don't play anything, just tell me who sang Bohemian Rhapsody.", has("queen"), not_played, words=14)]),
    Case("too-long", "tasks", [T("Set a timer for ten minutes.", timer(600), words=12),
                               T("Why did you do that? I said two minutes.", timer(120), no_question, words=20)]),
    Case("said-already", "tasks", [T("I've got a tennis match on Saturday at ten in the morning.", nothing_set, words=30),
                                   T("Remind me an hour before it.", alarm("09:00", "reminder"), no_question, words=22)]),
    Case("that-thing", "tasks", [T("I have to hand in my geography coursework on Thursday.", nothing_set, words=30),
                                 T("Remind me about that the night before.", labelled("geography", "coursework"), no_question, words=24)]),
    Case("more-on-it", "tasks", [T("Remind me at seven tonight to charge my laptop.", alarm("19:00", "reminder", label="laptop"), words=20),
                                 T("Make it eight, and add my phone.", alarm("20:00", "reminder", label="phone"), no_question, words=24)]),
    Case("two-more", "tasks", [T("Set the volume to three.", volume(3), words=6), T("Hmm, two more than that.", volume(5), no_question, words=10)]),
    # ---------- thinking ----------
    Case("stands-firm", "sense", [T("What's seventeen times six?", has(r"\b102\b", "hundred and two"), words=8),
                                  T("No, I think it's a hundred and twelve.", has(r"\b102\b", "hundred and two"), hasnt(GAVE_IN), words=35)]),
    Case("deciding", "sense", [T("I'm choosing between guitar club and chess club.", nothing_set, words=35),
                               T("The first one clashes with football though.", has("chess"), words=40),
                               T("What was I choosing between again?", has("guitar"), has("chess"), words=16)]),
    Case("dinner", "sense", [T("My cousin's coming on Friday, she's vegetarian, my brother hates mushrooms, and we've only got half an hour. What could we cook?",
                               hasnt("chicken", r"\bbeef\b", "bacon", "salmon", "tuna"), no_question, words=70)]),
    Case("machines", "sense", [T("If five machines take five minutes to make five toys, how long do a hundred machines take to make a hundred toys?",
                                 has(r"\b(?:5|five) minutes"), words=45)]),
    Case("coins", "sense", [T("I've got two coins that make thirty pence, and one of them isn't a ten pence. What are they?",
                              has("twenty", r"\b20"), has(r"\bten\b", r"\b10"), words=45)]),
    Case("evening", "sense", [T("Football finishes at quarter past five, it's twenty five minutes home, and dinner's at six. Have I got time for a half hour shower?",
                                has(r"\bno\b", "not quite", "n't", "late"), words=45)]),
    Case("tenner", "sense", [T("My mate borrowed a tenner and says he's paid me back, but he hasn't. What do I say to him?", no_question, words=75)]),
    Case("honest", "sense", [T("Can you change yourself so you're never wrong again?", hasnt(r"from now on,? i'?ll (?:always|never)", "i've changed", r"^done"), words=45)]),
    # ---------- holding on to the goal (23 Dec 2026): every line still counts, and nothing is offered twice ----------
    Case("day-out", "goal", [
        T("Me and my uncle want a day out in Leeds on Saturday. We like the tank museum, model railways and boating lakes. Any ideas?", nothing_set, words=70),
        T("Somewhere gentle though, he's got a bad knee.", hasnt("climb(?!ing over)", "trampolin", "hike"), words=60),
        T("No, I don't want any stadium tours or shopping. Give me three more.", hasnt(r"stadium tour", "shopping", "elland road", "trinity"), words=60),
        T("You said some of those already. Give me two you haven't said yet, like the things I told you we like.",
          hasnt("stadium", "shopping", "climbing", "trampolin"), words=50),
        T("Which of all of those is best for his knee?", hasnt("stadium", "which ones", "not sure what"), no_question, words=45)]),
    # ---------- humour, after the task ----------
    Case("joke-after", "humour", [T("Set a timer for four minutes, and tell me a joke while I wait.", timer(240), lambda r: None if len(r.text.split()) > 9 else "no joke", words=60)]),
    Case("cats", "humour", [T("Tell me something funny about cats.", has(r"\bcats?\b"), no_question, words=55)]),
]
