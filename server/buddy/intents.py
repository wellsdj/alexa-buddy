"""Instant, deterministic handling of the things people say most. No model call, so
these work even when the internet is down, and they never mis-hear a time."""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from dataclasses import dataclass, field
from datetime import datetime

from .timeparse import find_clock, find_date, find_duration, find_repeat, resolve_clock, words_to_digits

WAKE_PREFIX = re.compile(
    r"^\s*(?:((hey|hi|hay|a|okay|ok|yo|hello|oi)[\s,]+)?(buddy|budd?ie|body|bodie|bud|buddha|bodhi|birdie)|"
    # Dec 2026: "Hey Buggy" (how the ears heard "Hey Buddy") wasn't counted as the wake word. Only with the "hey".
    r"(?:hey|hi|hay|okay|ok)[\s,]+(?:buggy|bubby|puddy))\b[\s,.!?:-]*", re.I)
NUMBER_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                "seven": 7, "eight": 8, "nine": 9, "ten": 10, "max": 10, "maximum": 10, "full": 10}


@dataclass
class Intent:
    name: str
    args: dict = field(default_factory=dict)


def strip_wake(text: str) -> str:
    return WAKE_PREFIX.sub("", text, count=1).strip()


# "Hey buddy" as the ears often hear it, anywhere in a sentence (not "my buddy", which has no hey/hi/ok).
WAKE_ANYWHERE = re.compile(
    r"\b(hey|hay|hi|ok|okay|oi|yo|a)[\s,.!]+(budd\w*|bod(y|ie|ies|i)?|bud|buddha|birdie|bodhi|baddie|betty|"
    r"bunny|buggy|puddy|buddie)\b", re.I)


def wake_heard(text: str) -> bool:
    """A "hey buddy" anywhere in what was heard, allowing for the usual mishearings."""
    return bool(WAKE_ANYWHERE.search(text or "")) or has_wake(text)


def is_echo(heard: str, spoken: str) -> bool:
    """Is this just Buddy's own words coming back (through a radio or speaker the mic can hear)?"""
    if has_wake(heard):
        return False
    h = [w for w in (re.sub(r"[^a-z0-9']", "", t) for t in heard.lower().split()) if w]
    said = [w for w in (re.sub(r"[^a-z0-9']", "", t) for t in spoken.lower().split()) if w]
    if len(h) < 4:  # a short answer often reuses Buddy's words ("the second one"): only a statement's last words
        return len(h) >= 2 and not spoken.rstrip().endswith("?") and said[-len(h):] == h
    same = sum(b.size for b in SequenceMatcher(None, h, said, autojunk=False).get_matching_blocks() if b.size >= 2)
    return same >= 0.7 * len(h)


_HALT = {"stop", "wait", "quiet", "pause", "shush", "shh", "enough", "buddy", "no"}


def says_something_new(heard: str, spoken: str) -> bool:
    """Is that someone talking over Buddy? Not a cough, a bump, or Buddy's own words coming back through the mic:
    it takes "stop" or the like, or at least two words Buddy isn't saying itself."""
    words = re.findall(r"[a-z0-9']+", (heard or "").lower())
    said = set(re.findall(r"[a-z0-9']+", (spoken or "").lower()))
    new = [w for w in words if w not in said]
    return bool(_HALT & set(new)) or (len(new) >= 2 and len(new) * 2 >= len(words))


def strip_echo(heard: str, spoken: str) -> str:
    """Remove Buddy's own words from the start of what was heard after cutting in on it
    ("Little more of it. But hold on..." -> "But hold on...")."""
    tokens = heard.split()
    norm = [re.sub(r"[^a-z0-9']", "", t.lower()) for t in tokens]
    said = [re.sub(r"[^a-z0-9']", "", t.lower()) for t in spoken.split()]
    said = [w for w in said if w]
    best = 0
    for k in range(min(len(norm), 12), 0, -1):  # longest opening run that Buddy itself said
        pre = norm[:k]
        if not all(pre):
            continue
        for i in range(len(said) - k + 1):
            window = said[i:i + k]
            # the last word may be cut short by the interruption ("Mel" for "Melt")
            if pre[:-1] == window[:-1] and window[-1].startswith(pre[-1]):
                best = k
                break
        if best:
            break
    if best == 1 and norm[0] in ("no", "yes", "yeah", "ok", "okay", "right", "so", "and", "but", "i", "it", "the", "a"):
        best = 0  # one common word on its own is probably theirs
    rest = " ".join(tokens[best:]).lstrip(" ,.;:-")
    return strip_wake(rest) or rest


def has_wake(text: str) -> bool:
    return bool(WAKE_PREFIX.match(text or ""))


# The name with no "hey" and no pause after it, going straight into something that isn't a question or an order:
# talking about Buddy ("Buddy merch would be brilliant"), which used to count as calling it.
_BARE_NAME = re.compile(r"^\s*(buddy|budd?ie|body|bodie|bud)\b(?!\s*[,.!?:-]|\s*$)\s*(?P<next>[a-z']+)?", re.I)
_CALLS = set("what what's whats when where who how why which can could would will set play turn tell remind stop cancel "
             "add make put check find give text call show start change go read wake volume do did off snooze pause "
             "skip please quick i i'm i've are is have".split())


def about_buddy(text: str) -> bool:
    m = _BARE_NAME.match(text or "")
    return bool(m) and (m.group("next") or "").lower() not in _CALLS


# "Off" and friends: Buddy goes quiet and stops listening to the room until the next "hey buddy".
_OFF_CORE = (r"(turn|switch|power|shut) (yourself |it )?(off|down)|(you can )?(turn|switch) off|off|"
             r"power down|go (to sleep|away|quiet)|sleep|shut up|be quiet|quiet|silence|hush|shush|"
             r"stop (listening|talking|it)|leave me alone|that'?s (all|it|enough)|enough|i'?m (done|good|fine)|"
             r"we'?re done|(good)?bye|see you( later)?|later|you can go|off you go|that'?ll do|done|all good|nothing else|"
             r"that'?s everything|(good|nighty|night) ?night|talk (to you )?later|catch you later|ta ?ra")
_OFF = re.compile(
    r"((ok|okay|alright|all right|right|yeah|yes|no|cool|great|fine|thanks|thank you|cheers|buddy|please|"
    r"now|just|you can|can you|could you|and|so|well|oh|um|uh|never ?mind|actually|anyway|"
    r"anybody|everybody|nobody|body|bud)[ ,]*)*"
    r"(" + _OFF_CORE + r")"
    r"([ ,]*(now|then|please|thanks|thank you|cheers|buddy|for now|mate|for a bit|for a while|bye|"
    r"goodbye|off|already))*")


# Words that mean the answer to "who's this?" isn't a name.
NOT_NAMES = {
    "what", "who", "why", "how", "when", "where", "which", "can", "could", "would", "will", "should", "is", "are",
    "do", "does", "did", "the", "a", "an", "no", "nope", "nobody", "noone", "nothing", "never", "mind", "stop",
    "off", "sorry", "okay", "ok", "not", "telling", "you", "your", "buddy", "set", "play", "tell", "turn", "alarm",
    "timer", "weather", "time", "please", "thanks", "thank", "yes", "yeah", "hmm", "um", "uh", "just", "again",
    "doesn't", "matter", "secret", "guess", "someone", "somebody", "friend", "me", "him", "her", "them", "it",
    "that", "this", "here", "there", "now", "today", "tomorrow", "volume", "music", "song", "remind", "what's",
    # Everyday words that came out as a "name" when a sentence was mis-heard ("Say About").
    "say", "said", "about", "like", "know", "think", "got", "have", "want", "going", "gonna", "need", "mean", "look",
    "see", "get", "go", "really", "maybe", "actually", "wait", "hang", "hold", "sure", "fine", "good", "great",
    "hungry", "tired", "busy", "back", "home", "done", "ready", "right", "wrong", "and", "but", "or", "if", "so",
    "for", "with", "of", "to", "in", "on", "at", "by", "from", "up", "down", "out", "over", "all", "some", "any",
    "one", "two", "three", "my", "mine", "we", "us", "they", "he", "she", "i", "am", "was", "were", "be", "been",
}


def correction_name(text: str) -> str | None:
    """'No, I'm Wells', 'it's Wells, not Sam', 'that's not me, it's Wells': Buddy got the voice wrong.
    The right name, or None. Needs the 'no' / 'not' so 'I'm tired' never counts."""
    t = strip_wake(text).strip().lower()
    t = " ".join(re.sub(r"[.!?,]+", " ", t).split())
    m = (re.fullmatch(r"(?:no|nope|nah|wrong)(?: (?:that's|that is) not me)?(?: no)? (?:it's|it is|this is|i'm|i am|"
                      r"its) ([a-z][a-z'-]+)(?: not [a-z]+)?", t)
         or re.fullmatch(r"(?:that's|that is) not me (?:it's|i'm|it is|i am|its) ([a-z][a-z'-]+)", t)
         or re.fullmatch(r"(?:it's|it is|this is|i'm|i am|its) ([a-z][a-z'-]+) not [a-z]+", t))
    if not m or m.group(1) in NOT_NAMES or len(m.group(1)) < 2:
        return None
    return m.group(1)[:1].upper() + m.group(1)[1:]


def name_answer(text: str) -> str | None:
    """The name in an answer to "who's this?": "It's Sam", "I'm Sam Jones", "Sam here", "Sam". None if
    it isn't a name (they asked something else, or said "never mind")."""
    t = strip_wake(text).strip().lower()
    t = re.sub(r"[.!?,]+", " ", t)
    t = re.sub(r"\b(oh|um+|uh+|er+m?|hi|hiya|hello|hey|yeah|yes|well|so|sorry)\b", " ", t)
    t = re.sub(r" (here|speaking|again)$", "", " ".join(t.split()))
    m = re.fullmatch(r"(?:it'?s|it is|this is|i'?m|i am|my name'?s|my name is|call me|you can call me|its)?\s*"
                     r"([a-z][a-z'-]+(?: [a-z][a-z'-]+)?)", t)
    if not m:
        return None
    words = m.group(1).split()
    if any(w in NOT_NAMES for w in words) or any(len(w) < 2 for w in words):
        return None
    # Mishearings of Buddy's own name, or one word said twice, aren't a person (Dec 2026: room talk heard as
    # "Body, bodies, bodies" got a new voice saved as "Bodies Bodies", which then took the place of the owner's).
    if any(re.fullmatch(r"budd\w*|buds?|bod|body|bodies|boddy|buddha", w) for w in words) or (len(words) == 2 and words[0] == words[1]):
        return None
    return " ".join(w[:1].upper() + w[1:] for w in words)


def wants_off(text: str) -> bool:
    """"Off" said as a command anywhere in a short sentence: "er off, I'll do it in settings", "no, I said
    off", "go off". Not "turn off my alarm" or "off to school"."""
    if is_off(text):
        return True
    t = re.sub(r"[,.!?]", " ", (text or "").lower())
    t = re.sub(r"\s+", " ", t).strip()
    if len(t.split()) > 14 or re.search(r"\b(alarm|timer|reminder|light|tv|music|radio|heating|lamp)s?\b", t):
        return False
    return bool(re.search(r"(^|\b(said|just|er|um|uh|no|ok|okay|now|please|go|turn|switch|buddy))\s*off\b(?! (to|for|the|my|a|an|at|with)\b)", t))


def is_off(text: str) -> bool:
    """Short "go away" type sentences, in lots of wordings. Never things like "turn off my alarm"."""
    t = _norm(text) if text else ""
    t = re.sub(r"[,.!?]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if not t or len(t.split()) > 8 or re.search(r"\b(alarm|timer|reminder|light|tv|music|radio|heating)s?\b", t):
        return False
    return bool(_OFF.fullmatch(t))


# Speech-to-text sometimes splits or misspells everyday words ("Can you tell me the weather to morrow?"),
# and then nothing recognises them. Put them back together before anything reads the sentence.
MISHEARD = [
    (re.compile(r"\b(?:to|2|tu)[ -]?mor+o[wh]?\b|\btomor+[ -]?r?ow\b|\btmrw\b|\btmr\b", re.I),
     "tomorrow"),
    (re.compile(r"\bto[ -]?nite\b", re.I), "tonight"),
    (re.compile(r"\bhow wrong (is|'s|have)\b(?=.*\bleft\b)", re.I), r"how long \1"),
]


def fix_heard(text: str) -> str:
    for pattern, word in MISHEARD:
        text = pattern.sub(word, text)
    return text


def _norm(text: str) -> str:
    t = text.lower().strip()
    t = re.sub(r"[“”\"]", "", t)
    t = re.sub(r"[.!?]+$", "", t).strip()
    t = re.sub(r"^(?:(?:uh|um|er|erm|oh|so|now|right|and|well|yeah|okay|ok|hey|buddy)[ ,]+)+", "", t)  # "um, what's the time"
    t = re.sub(r"^(please|can you|could you|would you|will you|can u)\s+", "", t)
    t = re.sub(r"\s+please$", "", t)
    return t


def ring_command(text: str) -> tuple[str, int | None] | None:
    """What was said while an alarm rang, without "hey buddy": ("stop", None), ("snooze", minutes) or None.
    Only short phrases count, so a song or the radio in the background can't stop the alarm."""
    t = _norm(text)
    if not t or len(t.split()) > 8:
        return None
    if re.search(r"\b(snooze|more minutes?|few minutes|later|not yet)\b", t):
        digits = words_to_digits(t)
        m = re.search(r"\b(\d+) (more )?minutes?\b", digits)
        d = find_duration(digits)
        mins = int(m.group(1)) if m else ((d[0] // 60) if d and d[0] >= 60 else None)
        return ("snooze", mins if mins and mins <= 60 else None)
    if re.search(r"\b(stop|stop it|off|enough|dismiss|cancel|shut up|quiet|i'?m up|i'?m awake|awake|"
                 r"i'?m getting up|that'?s fine|ok(ay)? i'?m up|alright i'?m up)\b", t):
        return ("stop", None)
    return None


# With one brain (stage 4), a quick rule only answers a short, plain line. Anything with a second request, a "don't",
# a "but" or a change of mind is Claude's: that's where the quick rules used to grab the wrong end of it.
_NOT_PLAIN = re.compile(r"\b(not|don'?t|never|but|instead|actually|because|unless|if|also|as well|rather than|"
                        r"and (then |can |could |will )?(tell|set|play|remind|put|turn|text|call|what|how|check|"
                        r"book|cancel|wake))\b", re.I)
PLAIN_WORDS = 14


_LEAD_IN = re.compile(r"^\W*(?:(?:and|also|so|okay|ok|right|um+|uh+|actually|now|then)\b\W*)+", re.I)


def plain(text: str) -> bool:
    """One short, straightforward thing, with nothing in it that could change what it means."""
    t = _LEAD_IN.sub("", strip_wake(text.strip()))
    return (len(t.split()) <= PLAIN_WORDS and not _NOT_PLAIN.search(t)
            and len([s for s in re.split(r"[.?!]+(?:\s|$)", t) if len(s.split()) > 1]) <= 1)


# 22 Dec 2026: the rules caught sentences that only mention their word. "Did my alarm go off?" got "What time should I set it
# for?", and "0.9 recurring is less than one, is he right?" set an alarm for midnight. A rule may only act when it's
# plainly being told to; anything that asks or tells about the thing is Claude's, who does it a second later if it
# was a command after all. Family of rules -> what shows it isn't one.
_ABOUT = r"^(?:did|does|do|who|whose|why|how|when|what|what's|which|is|isn't|was|were|has|had|he|she|they|his|her|it|the|" \
         r"my \w+(?:'s)?|i(?:'ve| have)? (?:woke|timed|had|was|heard|like|slept|got up|missed))\b|" \
         r"\b(?:says?|said|thinks?|reckons?|told|went|rang|recurring|invented|(?:is|are) (?:he|she|it|that|they) right)\b"
_NOT_A_COMMAND = {
    "alarm": _ABOUT, "alarm_needs_time": _ABOUT, "alarm_in": _ABOUT, "timer": _ABOUT, "reminder": _ABOUT,
    "alarm_list": r"\b(?:happened|happen|went|gone|go off|did|didn't|why|yesterday|last|earlier|loud|sound)\b",
    "timer_left": r"\b(?:film|movie|match|game|lesson|battery|song|holidays?|school|term)\b",
    "time": r"\b(?:difference|zones?|of|machine|travel|signature|between)\b",
    "date": r"\b(?:of|for|between|night|idea)\b",
    "weather": r"\b(?:mars|moon|venus|jupiter|saturn|sun|space|planets?|films?|movies?|songs?|games?|fake|forecasters?|worst|"
               r"ever|cause[sd]?|history)\b",
    "journey": r"\bget to (?:be|sleep|know|do|see|meet|play|work out|the (?:bottom|point|end|top|next))\b",
}
_NOT_A_SONG = re.compile(r"^play (?:(?:with )?(?:me|us)\b ?)?(?:at |a (?:quick )?game|games?\b|chess|cards|cat and|i[- ]spy|"
                         r"truth or|twenty questions|20 questions|noughts|the (?:guitar|piano|drums|fool))", re.I)


# "Play something by, um, what's her name": he can't think of it. It isn't a title (22 Dec 2026: it was searched for as one).
_CANT_NAME_IT = re.compile(r"\b(?:what'?s (?:her|his|its|their) (?:name|face)|what was (?:it|that one|she|he) called|whatsit|what'?s it called|"
                           r"thingy|i can'?t (?:remember|think)|i forget|you know the one)\b", re.I)


_OTHER_SONG = re.compile(r"^(?:(?:oh|um|uh|er|no|nah|wait|actually|sorry|hang on|hold on)\b[\s,.]*)+(?:(?:can you |could you |please )?(?:make it|play|put on|"
                         r"change it to|switch it to|i meant|i said)) (?P<what>[^?]{2,50}?)(?: instead| please)*[.!]*$", re.I)
_NOT_ONE = re.compile(r"^(?:it|that|this|them|to|you|a bit|a little|louder|quieter|softer|slower|faster|stop\w*|off|loop|shuffle|repeat|again|"
                      r"something|anything|nothing|not|turn|set|pause|skip|next|what|who|why|how|when|where|the volume|volume|\d+|one|two|three|four|five|six|seven|eight|nine|ten)\b|"
                      r"\b(?:timer|alarm|reminder|minutes?|hours?|o'?clock)\b", re.I)


def other_song(text: str) -> str:
    """"No wait, make it Blur", just after some music was put on: what to play instead, or ""."""
    m = _OTHER_SONG.match(strip_wake(text or "").strip())
    what = m.group("what").strip(" .,!") if m else ""
    return "" if not what or _NOT_ONE.search(what) else what


def told_to(name: str, text: str) -> bool:
    """Is this rule really being asked for, or does the sentence only mention it?"""
    t = _norm(strip_wake(text or ""))
    if name == "music":
        return not _NOT_A_SONG.search(t) and not _CANT_NAME_IT.search(t)
    about = _NOT_A_COMMAND.get(name)
    return not (about and re.search(about, t))


def instant(name: str, text: str) -> bool:
    """May this quick rule answer without Claude? Stopping always does; "help" is better answered properly."""
    if not told_to(name, text):
        return False
    return (name in ("off", "stop", "snooze", "quiet_mode", "quiet_end", "not_for_you", "wake_why", "quiet_status",
                     "model_last", "model_setup", "model_choose")
            or (name == "music" and stops_music(text))
            or (name != "help" and plain(text)))


_SCIFI = r"(?:the )?sci(?:ence)?[ -]?(?:fi|fly|phi|five|fiction) mode"


def scifi_switch(text: str) -> Intent | None:
    """"Sci-fi mode on / off", or asking which it is."""
    t = re.sub(r"[^a-z0-9 ]+", " ", strip_wake(text or "").lower())
    t = " ".join(re.sub(r"\b(please|now|buddy|can you|could you)\b", " ", t).split())
    for on, verbs, word in ((True, "turn|switch|put|activate|enable|start|engage", "on"),
                            (False, "turn|switch|put|deactivate|disable|stop|end", "off")):
        plain_verbs = "activate|enable|start|engage" if on else "deactivate|disable|stop|end"
        if re.fullmatch(rf"(?:(?:turn|switch|put) {word} {_SCIFI}|(?:(?:{verbs}) )?{_SCIFI} {word}|"
                        rf"(?:{plain_verbs}) {_SCIFI})", t):
            return Intent("scifi", {"on": on})
    if re.fullmatch(rf"is {_SCIFI} (on|off)|are you in {_SCIFI}", t):
        return Intent("scifi", {"on": None})
    return None


# "What update / version number are you on?", however it's put, with the usual "um" and "okay" in front.
_UPD = r"(?:(?:software|app|buddy'?s?) )?(update|version)( number| version| update)?( of buddy)?"
_FILLER = re.compile(r"^((um+|uh+|er+|hmm+|okay|ok|so|right|and|well|yeah|please|buddy|can you|could you|"
                     r"can you tell me|could you tell me|do you know)[, ]+)+")
_UPDATE_NUMBER = re.compile(
    rf"((what|which)('?s| is| are)? (your|the|buddy'?s)( current)? {_UPD}( are you( on| running| at)?)?|"
    rf"(what|which) {_UPD} (are you|is this|is buddy|is it|do you have)( on| running| at)?|"
    rf"(tell me|say|read( out)?|give me|show me) (me )?(your|the|buddy'?s) {_UPD}|"
    rf"(update|version) number)")


# "Say that again", "the last bit", "slower", "just the number": all about what Buddy last said (skills/repeat.py).
# ("talk slower" / "slow down" is the speaking-speed setting, which Claude changes: only THIS reply is meant here)
_REPEAT_SLOWER = (r"(?:(?:say|read|tell me)\s+)?(?:(?:that|it)\s+)?(?:again\s+)?"
                  r"(?:(?:a (?:bit|little|touch)|much|more|bit|little)\s+)?(?:slower|slowly)")
_REPEAT_LAST_BIT = (r"(?:(?:say|tell me|read|give me|repeat|what (?:was|is)|what's|just|only)\s+)*"
                    r"(?:the |that )?(?:last|final|end) (?:bit|part|sentence|line)(?: again| you said)?")
_REPEAT_NUMBER = (r"(?:(?:just|only) (?:the )?number|what(?:'s| was| is) the number(?: again)?|"
                  r"(?:say|tell me|give me) (?:just |only )?the number(?: again)?|(?:the )?number again)")
_REPEAT_ALL = (r"say (?:that|it) again|say again|again|repeat(?: that| it)?|what did you (?:just )?say|pardon|sorry|"
               r"come again|what was that")


def repeat_request(t: str) -> str:
    """Which kind of "again" this is ("all", "last_bit", "slower", "number"), or "" if it isn't one. `t` is normalised."""
    t = re.sub(r"\s+", " ", t.strip(" ,.?!"))
    for what, pat in (("slower", _REPEAT_SLOWER), ("last_bit", _REPEAT_LAST_BIT), ("number", _REPEAT_NUMBER),
                      ("all", _REPEAT_ALL)):
        if re.fullmatch(pat, t):
            return what
    return ""


def _asks_update_number(t: str) -> bool:
    return bool(_UPDATE_NUMBER.fullmatch(_FILLER.sub("", t.rstrip("?. ")).strip()))


# "What model did you use for that?" / "What model are you using?" (selfknow.py answers from what really happened).
_AI = r"(?:ai |a\.i\. |claude |language )?(?:model|brain|ai|a\.i\.)"
_MODEL_LAST = re.compile(
    rf"(?:what|which) {_AI} (?:did you (?:just )?use|was (?:that|it|used)|answered (?:that|it|me)|did (?:that|it)|"
    rf"made (?:that|it)|was that (?:from|done (?:on|with)|on)|did you (?:just )?answer (?:that|it|me) with|"
    rf"(?:did|was) that (?:answer )?(?:come from|use))(?: for (?:that|this|it|the last (?:one|answer|question)))?|"
    rf"who answered (?:that|it|me)|was that (?:haiku|sonnet)(?: or (?:haiku|sonnet))?|"
    rf"did you use (?:haiku|sonnet)(?: or (?:haiku|sonnet))?(?: for (?:that|this|it))?")
_MODEL_SETUP = re.compile(
    rf"(?:what|which) {_AI}s? (?:are you|do you|r u)(?: (?:using|on|running|running on|use|run on))?(?: (?:now|right now|"
    rf"at the moment|today))?|what are you (?:running on|powered by|built on)|what {_AI}s? do you (?:have|use)|"
    rf"(?:what|which) (?:ai|a\.i\.) are you|are you (?:haiku|sonnet|claude)")
_MODEL_VERB = re.compile(
    r"(?:just |now |okay |ok )*(?:use|switch(?: over)? to|change to|swap to|move to|go to|try|ask|"
    r"answer (?:that|this|it)(?: again)? (?:with|using|on)|redo (?:that|this|it) (?:with|using|on)|"
    r"do (?:that|this|it)(?: again)? (?:with|using|on)|put (?:me|it|yourself) on|always use|from now on use|"
    r"(?:can|could|will) you use)\b")
_MODEL_RESET = re.compile(
    r"(?:go |switch |change |get )?back to (?:haiku|(?:the |your )?(?:normal|usual|default|everyday) (?:model|brain))"
    r"(?: (?:now|please|again|then))*|(?:stop|don'?t keep) using sonnet|use (?:the |your )?(?:normal|usual|default) "
    r"(?:model|brain) again|(?:reset|undo) (?:the |your )?model(?: choice)?")
_SCOPE_ALWAYS = r"from now on|always|for everything|for good|by default|permanently|every time|forever"
_SCOPE_CHAT = r"for the rest of (?:this|the|our) (?:chat|conversation)|(?:for|in) (?:this|the) (?:chat|conversation)|for now|for a bit|for a while"
_SCOPE_ONCE = r"for (?:that|this|it|that one|this one|the last (?:one|answer|question))|again|instead|this time"


def model_question(t: str) -> Intent | None:
    """"What model did you use for that?" -> model_last; "what model are you using?" -> model_setup."""
    t = _FILLER.sub("", t.rstrip("?. ")).strip()
    if _MODEL_LAST.fullmatch(t):
        return Intent("model_last")
    if _MODEL_SETUP.fullmatch(t):
        return Intent("model_setup")
    return None


def model_request(t: str) -> Intent | None:
    """"Use Sonnet for that", "use Sonnet for the rest of this chat", "always use Sonnet", "go back to normal".
    Only when that's ALL they said: "use Sonnet to write me a poem" goes to Claude (its choose_model tool)."""
    from .selfknow import pick
    t = _FILLER.sub("", t.rstrip("?. ")).strip()
    if len(t.split()) > 14:
        return None
    if _MODEL_RESET.fullmatch(t):
        return Intent("model_choose", {"model": "haiku", "scope": "reset"})
    key = pick(t)
    if key is None:
        return None
    m = _MODEL_VERB.match(t)
    always = re.search(rf"\b(?:{_SCOPE_ALWAYS})\b", t)
    if not m and not always:
        return None
    once = bool(re.search(rf"\b(?:{_SCOPE_ONCE})\b|^(?:answer|redo|do) ", t))
    chat = re.search(rf"\b(?:{_SCOPE_CHAT})\b", t)
    # Whatever's left once the verb, the model and the "how long" are taken out must be nothing but filler.
    rest = t[m.end():] if m else t
    for pat in (_SCOPE_ALWAYS, _SCOPE_CHAT, _SCOPE_ONCE, r"always use|from now on use|use"):
        rest = re.sub(rf"\b(?:{pat})\b", " ", rest)
    from .selfknow import _PICK
    rest = re.sub(rf"\b(?:{dict(_PICK)[key]})\b", " ", rest)
    rest = re.sub(r"\b(?:please|now|then|instead|buddy|the|model|models|brain|one|claude|ai|5\.5|five point five|"
                  r"me|you|your|just|okay|ok|and|on|with|using|answer|again|for|it|that|this|to)\b", " ", rest)
    if rest.strip(" ,"):
        return None
    scope = "always" if always else "chat" if chat else "once" if once else "chat"
    return Intent("model_choose", {"model": key, "scope": scope})


# "What have I spent?", "how much has Buddy cost this month?"
_SPEND = re.compile(
    r"(what|how much)( have| has| did| do)?( i| we| you| buddy)?( spent| spend| spending| cost| used)( so far| today|"
    r" this month| on (buddy|claude|this))?( so far| today| this month)?|"
    r"how much (money )?(have i|did i|have we|has buddy|have you) (spent|spend|cost|used)( so far| today| this month)?|"
    r"(what'?s|what is|show me|tell me|give me) (my|the|buddy'?s) (spend|spending|bill|cost|costs)( so far| today| "
    r"this month)?|how much is buddy costing( me)?( so far| today| this month)?")


def _asks_spend(t: str) -> bool:
    return bool(_SPEND.fullmatch(_FILLER.sub("", t.rstrip("?. ")).strip()))


# ---------- Plan A (Buddy 2): quiet mode, "not you", "why did you answer that?" ----------
_DUR = r"(?:for|during)\s+(?P<dur>(?:a|an|one|two|three|half an?|\d+|[a-z]+)\s+(?:minutes?|mins?|hours?|hrs?)|an? hour|half an hour|a (?:bit|while)|the (?:evening|night)|tonight|the rest of the (?:evening|night))"
_QUIET_ON = re.compile(
    r"(?:(?:shh+|shush|hush|sh)[ ,]+)?(?:"
    r"(?:i'?m|we'?re|i am|we are)\s+(?:(?:with|talking (?:to|with)|chatting (?:to|with)|having a (?:chat|conversation|talk) with)"
    r"\s+(?:my |me |the )?(?!you\b|u\b|yourself\b)[a-z'][a-z' ]{1,25}?|in a (?:conversation|meeting|call)(?: with [a-z' ]{2,25}?)?)"
    r"|(?:go(?:ing)?|get|switch|turn|put yourself)?\s*(?:in|into|to|on)?\s*(?:the\s+)?(?:quiet|company|talking|we'?re talking|careful)\s+mode(?:\s+on)?"
    r"|(?:turn|switch) on (?:the\s+)?(?:quiet|company|talking|careful)\s+mode"
    r"|(?:be|keep|stay) (?:quiet|out of it)\s+(?:unless|until)\s+i\s+(?:say|call)\s+(?:hey\s+)?(?:buddy|you)(?:\s+(?:properly|clearly))?"
    r"|(?:only|just) (?:wake up|listen|answer|respond) (?:if|when) i (?:say|call) (?:hey\s+)?(?:buddy|you)(?:\s+(?:properly|clearly))?"
    r"|(?:shush|hush|be quiet|keep quiet|stay quiet|don'?t (?:butt|jump) in|stop (?:butting|jumping) in)\s+" + _DUR +
    r"|don'?t (?:butt|jump) in|stop (?:butting|jumping) in(?: on us)?"
    r")(?:[ ,]+(?:so )?(?:shh+|shush|hush|be quiet|keep quiet|stay quiet))?(?:[ ,]+" + _DUR.replace("?P<dur>", "?P<dur2>") + r")?(?:[ ,]+(?:please|now|thanks|thank you|ok))?")
_QUIET_OFF = re.compile(
    r"(?:(?:go |switch |turn )?(?:back )?(?:to )?(?:normal|listening) mode(?: on| please)?|back to normal|"
    r"(?:end|stop|cancel|turn off|switch off|leave|exit|come out of|finish) (?:the )?(?:quiet|company|talking|careful) mode|"
    r"(?:quiet|company|talking|careful) mode off|you can (?:listen|talk|join in|listen in) (?:again|now)|"
    r"(?:we'?re|i'?m) (?:done|finished) (?:talking|chatting)(?: now)?)(?:[ ,]+(?:please|now|thanks|thank you))?")
_WAKE_WHY = re.compile(
    r"(?:why|how come) (?:did|do) you (?:just )?(?:answer|reply|respond|wake(?: up)?|butt in|jump in|start talking|turn on|"
    r"chime in|come on|light up)(?: (?:that|to that|then|me|there|just now|now))*|"
    r"what made you (?:answer|wake up|reply|respond|butt in|jump in)(?: (?:that|then|just now|there))*|"
    r"why (?:are|were) you (?:listening|awake)(?: just now)?")
_NOT_YOU = re.compile(
    r"(?:(?:no|oh|sorry|nah|buddy)[ ,]+)*(?:"
    r"(?:i|we)(?:'?m| am|'?re| are| was| were)? not (?:talking|speaking) to you|(?:i|we) (?:wasn'?t|weren'?t) (?:talking|speaking) to you|"
    r"not (?:you|for you|to you)|(?:that|it|this)(?: was|'s| is|) (?:not|n'?t) (?:for|to) you|(?:that|it) wasn'?t (?:for|to) you|"
    r"i didn'?t (?:call|ask|want|say) you|(?:no ?one|nobody) (?:called|asked|was talking to) you|"
    r"i wasn'?t asking you)(?:[ ,]+buddy)?")
_QUIET_STATUS = re.compile(
    r"(?:are you|you) in (?:quiet|company|talking|careful) mode|(?:what|which) (?:listening )?mode are you in|"
    r"are you being (?:careful|strict|quiet)|how are you listening(?: at the moment| now| right now)?")


# The Buddy 2 opening ("introduce v2"). The speech-to-text writes the version many ways: "V2", "v two", "V-2", "v.2",
# "B2", "version 2.0", "Buddy two". Only short, whole requests count, so "introduce v2 to my dad's laptop" doesn't.
_OPEN_VER = (r"(?:(?:buddy|version|v|vee|b)[ .-]?(?:2|two|to)(?:\.0| point (?:0|zero|oh))?|second version|"
             r"(?:the )?new version(?: of you)?)")
_OPEN_NOUN = r"(?:intro|introduction|opening|launch|launch video)"
_OPEN_TAIL = r"(?:,? (?:please|now|again|then|for me|one more time))*"


def is_opening_request(t: str) -> bool:
    t = re.sub(r"^(?:please |(?:can|could|will|would) you )+", "", t.strip(" ,.!?"))
    return bool(re.fullmatch(
        rf"(?:introduce|introduced|launch)(?: the| your)? {_OPEN_VER}(?: {_OPEN_NOUN})?{_OPEN_TAIL}|"
        rf"(?:play|do|start|show)(?: the| your)? {_OPEN_VER} {_OPEN_NOUN}{_OPEN_TAIL}|"
        rf"(?:play|do|start)(?: me)? your {_OPEN_NOUN}{_OPEN_TAIL}", t))


def quiet_mode(t: str) -> Intent | None:
    t = re.sub(r"[,.!?]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if _QUIET_OFF.fullmatch(t):
        return Intent("quiet_end")
    if _WAKE_WHY.fullmatch(t):
        return Intent("wake_why")
    if _NOT_YOU.fullmatch(t):
        return Intent("not_for_you")
    if _QUIET_STATUS.fullmatch(t):
        return Intent("quiet_status")
    m = _QUIET_ON.fullmatch(t)
    if m:
        dur = m.groupdict().get("dur") or m.groupdict().get("dur2") or ""
        return Intent("quiet_mode", {"minutes": quiet_minutes(dur)})
    return None


def quiet_minutes(dur: str) -> int | None:
    """"an hour" -> 60, "half an hour" -> 30, "the evening" -> None (until 11pm), "" -> 60."""
    d = (dur or "").strip()
    if not d:
        return 60
    if re.search(r"evening|night|tonight", d):
        return None
    if re.fullmatch(r"a (bit|while)", d):
        return 30
    if d.startswith("half"):
        return 30
    found = find_duration(words_to_digits(d.replace("an hour", "1 hour").replace("a hour", "1 hour")))
    return max(5, min(12 * 60, found[0] // 60)) if found else 60


def match(text: str, now: datetime, context: dict | None = None) -> Intent | None:
    context = context or {}
    t = _norm(text)
    if not t:
        return None

    if context.get("ringing") and re.search(r"\b(stop|off|i'?m up|awake|dismiss|cancel)\b", t):
        return Intent("stop")
    if re.fullmatch(r"(snooze|snooze( it| the alarm)?( for \w+ minutes?)?|five more minutes|"
                    r"(give me|just)? ?(a )?few more minutes)", t):
        d = find_duration(words_to_digits(t))
        return Intent("snooze", {"minutes": (d[0] // 60) if d else None})
    quiet = quiet_mode(t)
    if quiet:
        return quiet
    if is_off(t):
        return Intent("off")
    if re.fullmatch(r"(stop|cancel|never ?mind|nevermind|nothing|forget it|no thanks?|nope|no)", t):
        return Intent("stop")

    # Reading out a long list (memories): "keep going" means the next page, not "carry on talking".
    if re.fullmatch(r"(more|keep going|carry on|next|go on|continue|and\??)( please)?", t) and context.get("pager"):
        return Intent("more")
    if len(t.split()) <= 12 and re.search(
            r"\b(carry on|go on|keep going|as you were|(say|finish|tell me) what you were (saying|going to say)|"
            r"what were you (saying|going to say)|"
            r"you were saying|where were we|continue( please)?|sorry,? (carry|go) on|resume|"
            r"(pick (it )?up|start( again)?|go on) (from )?where you (left off|stopped|were))\b", t):
        return Intent("carry_on")
    voice = _voice(t)
    if voice:
        return voice
    if re.fullmatch(r"(start (a )?)?(new|fresh) (chat|conversation)( please)?|(a )?fresh start|"
                    r"let'?s (start (a new chat|fresh)|have a fresh start)", t):
        return Intent("new_chat")
    m = re.fullmatch(r"(?:add|put)(?: (?:this|a note))? (?:to|on|in) (?:the |your )?check ?-?up(?: file| list)?[:,]?"
                     r" (.+)|(?:note for|for) the check ?-?up[:,]? (.+)", t)
    if m:
        return Intent("checkup", {"action": "add", "note": m.group(1) or m.group(2)})
    if re.fullmatch(r"(?:please )?(?:check (?:yourself|your health|everything)|run (?:a |your )?(?:health ?check|self ?check|check ?up)|"
                    r"(?:are|is) (?:you|everything|all) (?:ok(?:ay)?|working|working (?:properly|fine)|alright|all right)|"
                    r"how are your (?:keys|connections|systems)|is everything (?:connected|working))\??", t):
        return Intent("health")
    if is_opening_request(t):
        return Intent("introduce_v2")
    if re.fullmatch(r"(?:please )?(?:give me |tell me )?(?:my |the )?(?:morning )?(?:rundown|run down|briefing|brief)(?: please)?|"
                    r"what'?s on today|what have i got (?:on )?today|what'?s happening today", t):
        return Intent("moment", {"kind": "morning"})
    if re.fullmatch(r"(?:give me |tell me )?(?:my |the )?evening (?:rundown|briefing|brief|recap)|what'?s on tomorrow|what have i got tomorrow", t):
        return Intent("moment", {"kind": "evening"})
    if re.fullmatch(r"(?:what|which) (?:projects|folders) (?:do you|can you) (?:know|work (?:in|on)|have)|(?:list|show|read) (?:me )?(?:my |your |the )?projects", t):
        return Intent("project", {"what": "list"})
    m = re.fullmatch(r"(?:please )?(?:code )?(?:review|check|look over|find (?:any )?(?:flaws|bugs|problems) in) (?:the |my )?(.{2,40}?) (?:project|code|repo|codebase)", t)
    if m:
        return Intent("project", {"what": "review", "name": m.group(1)})
    m = re.fullmatch(r"(?:please )?(?:any|have i got any|do i have any|did i get any|got any)(?: new)? (?:e-?mails?|messages?|mail)(?: (?:from|by) (?:the )?(.{2,40}?))?(?: today| lately| recently| this week)?|"
                     r"(?:did|has|have) (.{2,30}?) (?:e-?mail(?:ed)?|sent) me(?: anything)?(?: lately| today)?|"
                     r"(?:check|read) my (?:e-?mails?|inbox|mail)", t)
    if m:
        return Intent("inbox", {"who": (m.group(1) or m.group(2) or "").strip()})
    _page = r"(?:what'?s next|the next list|next list|the roadmap|roadmap|the website|the progress page|the progress website|buddy'?s plan|the buddy plan|my buddy website)"
    m = re.fullmatch(r"(?:please )?(?:add|put) (.{3,300}?) (?:to|on|onto) " + _page, t) or \
        re.fullmatch(r"(?:please )?(?:add|put) (?:to|on) " + _page + r"[:,]? ?(.{3,300})", t)
    if m and re.fullmatch(r"(?:something|anything|a thing|one more thing|another thing|one more|another one|a new "
                          r"(?:thing|item|one)|an item|something new|some(?:thing)? else|that|this|it)(?: (?:new|else))?",
                          m.group(1).strip()):
        return Intent("progress", {"what": "ask", "generic": False})  # no item said yet: ask what (Dec 2026)
    if m:
        return Intent("progress", {"what": "add", "idea": m.group(1)})
    # Journeys (Dec 2026): "how long to get to Kew Gardens", "how long does it take to walk to the station".
    m = re.fullmatch(r"(?:how long (?:does it take|will it take|would it take|is it) |how long )(?:me )?(?:to )?"
                     r"(?P<how>get|go|walk|cycle|bike|drive|train|tube|bus)(?: it)? (?:to|into) (?P<to>[a-z0-9' .&-]{2,60}?)"
                     r"(?: from (?:here|home|my house))?(?: by (?P<by>car|train|tube|bus|bike|foot))?", t) or \
        re.fullmatch(r"how (?:do|can|would) i get to (?P<to>[a-z0-9' .&-]{2,60}?)(?P<how>)(?: by (?P<by>car|train|tube|bus|"
                     r"bike|foot))?", t)
    if m:
        return Intent("journey", {"to": m.group("to").strip(), "how": (m.group("how") or "") + " " + (m.group("by") or "")})
    m = re.fullmatch(r"(?:open|show me|show|bring up|put up|get) (?:google )?maps? (?:to|for|directions to) "
                     r"(?P<to>[a-z0-9' .&-]{2,60})|(?:open|show me|show) (?:the )?directions to (?P<to2>[a-z0-9' .&-]{2,60})"
                     r"(?: on (?:google )?maps)?", t)
    if m:
        return Intent("journey", {"to": (m.group("to") or m.group("to2")).strip(), "map": True, "how": ""})
    # Stocks: "how are my stocks", "add apple to my stocks", "what's the ftse at".
    if re.fullmatch(r"(?:how are|how'?s|what are|check|read) (?:my|the) (?:stocks|shares|stock list|watch ?list)(?: doing)?"
                    r"(?: today)?", t):
        return Intent("stocks", {"action": "list"})
    m = re.fullmatch(r"(?:add|put) (?P<name>[a-z0-9' .&^-]{2,40}?) (?:to|on) (?:my )?(?:stocks|shares|stock list|watch ?list)", t)
    if m:
        return Intent("stocks", {"action": "add", "name": m.group("name")})
    m = re.fullmatch(r"(?:take|remove) (?P<name>[a-z0-9' .&^-]{2,40}?) (?:off|from) (?:my )?(?:stocks|shares|stock list|"
                     r"watch ?list)", t)
    if m:
        return Intent("stocks", {"action": "remove", "name": m.group("name")})
    m = re.fullmatch(r"(?:what'?s|what is|how'?s|how is) (?:the )?(?P<name>[a-z0-9' .&^-]{2,40}?) (?:share price|stock price|"
                     r"stock|shares)(?: at| doing)?(?: today)?|(?:what'?s|what is|how'?s|how is) the (?P<idx>ftse(?: 100| 250)?|"
                     r"nasdaq|dow(?: jones)?|s ?(?:&|and) ?p(?: 500)?)(?: at| doing)?(?: today)?", t)
    if m:
        return Intent("stocks", {"action": "price", "name": m.group("name") or m.group("idx")})
    # "Add something to the progress page", "add one more thing to the list": ask what (the code saves the answer).
    _ask_target = (r"(?:(?:to|on|onto) (?:the |my |your )?(?P<target>list|page|website|progress page|progress website|"
                   r"what'?s next|build next(?: list| item)?|next list|roadmap|next build list)"
                   r"(?: (?:for|of) (?:what'?s next|what (?:claude|you) (?:would|will|should) build next|claude))?)")
    m = re.fullmatch(r"(?:(?:can|could|will) you |please |i'?d like (?:you )?to |i want (?:you )?to |let'?s |)"
                     r"(?:add|put) (?:something|one more thing|another thing|a thing|an item|a new item|one more|"
                     r"another one|another item|two more things|a couple (?:of )?(?:more )?things|some more things|"
                     r"more things) " + _ask_target + r"?(?: please)?", t)
    if m:
        return Intent("progress", {"what": "ask", "generic": (m.group("target") or "list") in ("list", "page")})
    m = re.fullmatch(r"(?:can you |could you |please )?(?:read|say|tell me)(?: out| me| back)*(?: what'?s on| what is on)?"
                     r" (?:the |my |your )?(?P<target>list|progress page|website|next list|build next list|"
                     r"what'?s next list)(?: please)?", t)
    if m:
        return Intent("progress", {"what": "read", "generic": m.group("target") == "list"})
    if re.fullmatch(r"what'?s next (?:on|for) (?:the )?(?:plan|list|website|roadmap|buddy)|what'?s next on the (?:progress page|website)|read (?:me )?(?:what'?s next|the next list)", t):
        return Intent("progress", {"what": "read"})
    if re.fullmatch(r"(what|which) skills (do you (have|know)|have you got)\??|(list|tell me) (my|your|the) skills|what can you do\?? ?skills?|my skills", t):
        return Intent("skill", {"what": "list"})
    m = re.fullmatch(r"(?:please )?(?:do|run|use|start|try|play) (?:the )?skill (?:of |called |for |named )?(.{2,40})|"
                     r"(?:please )?(?:do|run|use|start|try) (?:the )?(.{2,40}?) skill", t)
    if m:
        return Intent("skill", {"what": "run", "name": m.group(1) or m.group(2)})
    m = re.fullmatch(r"what does (?:the )?(.{2,40}?) skill do|what'?s (?:in )?(?:the )?(.{2,40}?) skill|show me (?:the )?(.{2,40}?) skill", t)
    if m:
        return Intent("skill", {"what": "show", "name": next(g for g in m.groups() if g)})
    m = re.fullmatch(r"(?:forget|delete|remove) (?:the )?(.{2,40}?) skill", t)
    if m:
        return Intent("skill", {"what": "forget", "name": m.group(1)})
    if len(t.split()) <= 8 and re.fullmatch(
            r"(what are you (doing|up to|working on)( now| right now)?|how'?s (the|that) job( going)?|how is (the|that) job going|"
            r"are you (still )?(working|busy)( on (it|that))?|what'?s the job status|job status|what'?s going on with (the|that) job)\??", t):
        return Intent("job_status", {"what": "status"})
    if len(t.split()) <= 8 and re.fullmatch(r"what'?s the plan\??|what are the steps\??|read (me )?the (plan|steps)|show me the plan", t):
        return Intent("job_status", {"what": "plan"})
    if len(t.split()) <= 8 and re.fullmatch(r"(pause|hold on) (the )?(job|that)|pause the job|carry on with the job|resume the job|stop the job|cancel the job", t):
        return Intent("job_status", {"what": "pause" if t.startswith(("pause", "hold")) else "stop" if t.startswith(("stop", "cancel")) else "resume"})
    if len(t.split()) <= 12 and re.search(
            r"\bai news\b|\b(any|what'?s|anything) new (in )?(ai|a\.i\.)\b|\bnew (ai|a\.i\.|frontier|language) models?\b|"
            r"\bany new models?\b|\bnew models? (out|released|come out|coming out)\b", t):
        return Intent("ai_news")
    if re.fullmatch(r"(do|run)( a| your| the)? (daily )?check ?-?up|what (do you|does buddy) need( to)? work on|"
                    r"what needs work|read( me)? the check ?-?up", t):
        return Intent("checkup", {"action": "read"})
    music = _music(t)
    if music:
        return music

    if re.fullmatch(r"(thanks|thank you|cheers|ta|thank you (buddy|so much|very much)|nice one|thanks (mate|buddy))", t):
        return Intent("thanks")
    if _asks_update_number(t):
        return Intent("update_number")
    model = model_question(t) or model_request(t)
    if model:
        return model
    if _asks_spend(t):
        return Intent("spend")
    again = repeat_request(t)
    if again:
        return Intent("repeat", {"what": again})
    vol = _volume(t)
    if vol:
        return vol
    m = re.fullmatch(r"(?:what'?s|what is|how much is|convert) (?:£|\$|€)?(\d+(?:\.\d+)?) ?(\w+?)s? (?:in|to|into) (\w+?)s?(?: please)?",
                     _digits(t).replace("us dollar", "dollar"))
    if m and m.group(2) in _MONEY and m.group(3) in _MONEY:
        return Intent("money", {"amount": float(m.group(1)), "from": _MONEY[m.group(2)], "to": _MONEY[m.group(3)]})
    sum_ = _sum(t)
    if sum_:
        return Intent("sum", {"sum": sum_})

    if re.search(r"\bwhat('?s| is) the time\b|\bwhat time is it\b|\bwhat time('?s| is) it\b|^time$", t):
        return Intent("time")
    if re.search(r"\b(what('?s| is) (the|today'?s) date|what day is it|what('?s| is) today|what date is it)\b", t):
        return Intent("date")

    # Only asking about Buddy itself ("what can you do", "help" on its own): "help me cook pasta" is a request.
    if re.fullmatch(r"\W*(what can you do|what else can you do|help|help me|what are your commands|how do i use you"
                    r"|what are you able to do)\W*( please)?\W*", t):
        return Intent("help")

    if re.search(r"\b(what('?s| is) in your memory|what do you (know|remember) about me|"
                 r"what have you (learn(ed|t)|remembered)|list (your )?memor(y|ies)|read (me )?your memory)\b", t):
        return Intent("memory_list")

    alarm_list = re.search(r"\b(what|which|any|list|show|tell me)\b.*\b(alarms?|timers?|reminders?)\b", t)
    if alarm_list and not re.search(r"\b(set|cancel|delete|remove|turn off|stop)\b", t):
        kind = "timer" if "timer" in t else "reminder" if "reminder" in t else "alarm"
        return Intent("alarm_list", {"kind": kind})
    if re.search(r"\bhow (long|much time)\b.*\b(left|remaining)\b|\btime left\b", t) and "timer" in t:
        return Intent("alarm_list", {"kind": "timer"})
    if re.fullmatch(r"how (?:long|much time|much)(?: is|'s| has| have)? ?(?:(?:it|i|we)(?:'ve| have)? ?)?(?:got )?(?:left|to go)"
                    r"(?: on (?:it|that|the timer|my timer))?(?: now)?", t):
        return Intent("timer_left")  # (only if one timer is running; otherwise it's a question for Claude)
    if re.fullmatch(r"(?:no |oh )?(?:cancel|delete|scrap|stop|forget|undo) (?:that|it|the timer|that timer|my timer|"
                    r"that alarm|that reminder|that one)", t):
        return Intent("cancel_that", {"what": t.rsplit(" ", 1)[-1]})
    m = re.fullmatch(r"(cancel|delete|remove|clear|turn off) (all )?(of )?(my |the )?(alarms|timers|reminders)", t)
    if m:
        return Intent("alarm_cancel_all", {"kind": m.group(5)[:-1]})

    w = _weather(t)
    if w:
        return w

    for fn in (_timer, _reminder, _alarm):
        hit = fn(t, now)
        if hit:
            return hit
    return None


def _music_move(t: str) -> Intent | None:
    """Looping, and moving about: "skip 2 minutes", "go back 3 songs", "start it again"."""
    t = re.sub(r" please$", "", t)
    if re.fullmatch(r"(stop|no more) (looping|repeating)( it| this| the song)?|(turn |switch )?(loop|repeat) off|"
                    r"(turn|switch) off( the)? (loop|repeat)|unloop( it| this)?", t):
        return Intent("music", {"action": "loop", "query": "off"})
    if re.fullmatch(r"(loop|repeat)( the| this| my)? (playlist|album|list|queue)|loop (everything|them all)|"
                    r"(put|play) (the|this) (playlist|album) on (loop|repeat)", t):
        return Intent("music", {"action": "loop", "query": "playlist"})
    if re.fullmatch(r"loop( it| this| that)?( (song|track|tune|one))?|repeat (this|the) (song|track|tune)|"
                    r"(put|play) (it|this|that)( song| track)? on (loop|repeat)|(turn |switch )?(loop|repeat) on", t):
        return Intent("music", {"action": "loop", "query": "song"})
    if re.fullmatch(r"(start|play) (it|this|that|the song|this song) (again|over|from the (start|beginning|top))( again)?|"
                    r"restart( it| this| the song| this song)?|(go )?(back )?(to|from) the (start|beginning|top)", t):
        return Intent("music", {"action": "seek", "seconds": 0, "absolute": True})
    m = re.fullmatch(r"(skip|next|jump|go forward|go back|back|skip back)( forward| ahead| on)? ([2-9]|1\d) "
                     r"(songs|tracks|tunes)", words_to_digits(t))
    if m:
        return Intent("music", {"action": "previous" if "back" in m.group(1) else "next", "count": int(m.group(3))})
    if re.fullmatch(r"go back (a|1|one) (song|track|tune)", t):
        return Intent("music", {"action": "previous"})
    m = re.fullmatch(r"(?P<verb>fast forward|skip ahead|skip forward|jump ahead|jump forward|go forward|wind forward|"
                     r"forward|skip|jump|rewind|go back|skip back|jump back|wind back)( on| ahead| forward)?"
                     r"( (by )?(?P<amount>.+?))?( (of|on|in) (this|the) (song|track))?", t)
    if not m:
        return None
    verb, amount = m.group("verb"), m.group("amount")
    sign = -1 if "back" in verb or verb == "rewind" else 1
    if not amount:
        if verb in ("skip", "jump", "go back", "forward", "go forward"):
            return None  # "skip" is the next song; "go back" alone could mean anything
        return Intent("music", {"action": "seek", "seconds": -15 if sign < 0 else 30})
    amount = words_to_digits(amount)
    found = find_duration(amount)
    if not found or not re.fullmatch(r"(a |an |about )?[\d. ]*\s*(and a half )?(hours?|minutes?|mins?|seconds?|secs?)"
                                     r"( and a half)?( and \d+ (seconds?|secs?))?", amount):
        return None
    return Intent("music", {"action": "seek", "seconds": sign * found[0]})


_THE = r"(?:(?:the|this|that|my) )?"
_TUNES = r"(?:music|songs?|tunes?|track|playlist)"
_STOP_MUSIC = re.compile(rf"\b(?:(?:stop|pause|kill|mute) (?:playing )?{_THE}{_TUNES}|stop playing|"
                         rf"(?:turn|switch|shut|put) (?:off {_THE}{_TUNES}|{_THE}{_TUNES} off)|music off)\b")


def stops_music(text: str) -> bool:
    """A command to stop the music, anywhere in a short sentence. It's never left to Claude, which once said it had
    paused and hadn't (Dec 2026). Not "don't stop the music", "stop the music in ten minutes" or a question."""
    t = " ".join(re.sub(r"[,.!?]", " ", (text or "").lower()).split())
    if len(t.split()) > 16 or not _STOP_MUSIC.search(t):
        return False
    return not re.search(r"\b(don'?t|do not|never|not|did|why|how|have you|when|until|after|before|if|in \d+|"
                         r"in (a|an|one|two|five|ten|half)|at \d+|and (play|put))\b", t)


# While music plays, these words on their own mean the music (Dec 2026: turning a playlist off by name, "kill it" and
# "that's enough" went to Claude, and a short "..., off" left the music playing).
_HALT_MUSIC = re.compile(r"\b(stop|stop it|off|pause|enough|kill it|kill that|cut it|end it|silence|turn (it|that|this) "
                   r"off|switch (it|that|this) off)\b")
_NOT_THE_MUSIC = re.compile(r"\b(alarm|alarms|timer|timers|reminder|reminders|light|lights|tv|telly|heating|lamp|"
                            r"wi-?fi|mode|sci-?fi|talking|speaking|saying|reading|listening|asking|telling|that job|"
                            r"the job|search|searching|booking|checking|looking)\b")


def halts_music(text: str) -> bool:
    """Said while music is playing: is it "stop the music", however short ("stop", "pause", "turn the jazz off",
    "kill it", "that's enough")? Not "stop talking", "turn off my alarm", "don't stop" or a question."""
    t = " ".join(re.sub(r"[,.!?]", " ", strip_wake(text or "").lower()).split())
    if not t or len(t.split()) > 8 or not _HALT_MUSIC.search(t) or _NOT_THE_MUSIC.search(t):
        return False
    if re.search(r"\b(off|stop|pause) (to|for|at|with)\b|\b(played|playing|stopped|paused) (it|that|the)\b", t) and \
            not stops_music(t):
        return False  # "off to school", "stop for a sec at the shop": not a command to the music
    return not re.search(r"\b(don'?t|do not|never|not|why|how|have you|when|until|after|before|if|in \d+|"
                         r"in (a|an|one|two|five|ten|half)|at \d+|and (play|put)|what|who|is it|was it)\b", t)


def _music(t: str) -> Intent | None:
    """The music folder: the quick ones. Anything fancier ("play something chill for studying") goes to Claude."""
    t = re.sub(r"^(buddy|ok|okay|hey)[ ,]+", "", t)
    # "I want you to play the playlist called Epic" is still just "play Epic".
    t = re.sub(r"^(?:(?:no,? )?i (?:wanted|want|asked) you to|i said) (?=play |put on )", "", t)
    m = re.fullmatch(r"(?:play|put on|stick on|chuck on)(?: me)? (?:the |my |a )?playlist (?:called |named )(.+?)"
                     r"(?: please)?", t)
    if m:
        return Intent("music", {"action": "play", "query": m.group(1), "kind": "playlist"})
    if stops_music(t):
        return Intent("music", {"action": "pause"})
    move = _music_move(t)
    if move:
        return move
    if re.fullmatch(r"(add|save|put) (this|it|that)( song| track| one| tune)? (to|in|into) (my )?(favou?rites|likes|"
                    r"liked( songs)?|library)|(favou?rite|save|like) (this|it)( song| track| one| tune)?|"
                    r"i love this (song|track|one|tune)|(like|love) this (song|track|one|tune)", t):
        return Intent("music", {"action": "favourite"})  # "this" is always the song that's on: never asked which
    m = re.fullmatch(r"(?:play|queue|put|add|stick|chuck) (.+?) (?:next|up next|to the queue|in the queue|on the queue)"
                     r"(?: please)?|queue (?:up )?(.+?)(?: please)?", t)
    if m:
        what = re.sub(r"^(the (song|track|tune)|my) ", "", (m.group(1) or m.group(2) or "").strip())
        if what in ("this", "it", "that", "this song", "this one", "that song"):
            what = ""
        if what not in ("song", "track", "tune", "one", "the song", "the track", "the next song") and not (
                what and re.fullmatch(r"(some|any)thing|music|something else", what)):
            return Intent("music", {"action": "play_next", "query": what})
    m = re.fullmatch(r"what (?:did|have) (?:we|i) (?:listen(?:ed)? to|play(?:ed)?|been (?:listening to|playing))"
                     r"(?: (yesterday|today|this morning|this week|lately|recently|earlier))?|"
                     r"what (?:was|were) (?:i|we) (?:listening to|playing)(?: (yesterday|today|this week))?", t)
    if m:
        return Intent("music", {"action": "history", "query": m.group(1) or m.group(2) or ""})
    if re.fullmatch(r"(?:can you |could you |please )?(?:play|let me hear|let me listen to|show me|run through|go through)"
                    r"(?: me)?(?: (?:all|each|every one) of)?(?: (?:all )?(?:the|my|of the))? alarm (?:sounds|tones|ringtones|noises)"
                    r"(?:.* (?:choose|pick|decide|hear)(?: which| one| it)?.*)?", t) or re.fullmatch(
            r"(?:what|which) alarm (?:sounds|tones) (?:are there|do i have|have i got|can i (?:have|pick|choose))", t):
        return Intent("alarm_sounds")
    if re.fullmatch(r"(remove|take) (this|it|that)( song| track| one)? (out of|from) (my )?favou?rites|"
                    r"unfavou?rite (this|it)", t):
        return Intent("music", {"action": "unfavourite"})
    if re.fullmatch(r"(what|which) playlists (have i got|do i have|are there)|what('?s| is) in my music( folder)?", t):
        return Intent("music", {"action": "playlists"})
    if re.fullmatch(r"(pause|stop|turn off|kill|mute)( the)? (music|song|spotify|tune)s?|pause( it| that)?|music off", t):
        return Intent("music", {"action": "pause"})
    if re.fullmatch(r"(resume|unpause|carry on|continue|play|start|put on|turn on)( the)? (music|song|spotify|tunes)"
                    r"( again)?|resume( it)?|unpause( it)?|music on|play", t):
        return Intent("music", {"action": "resume", **({"spotify": True} if "spotify" in t else {})})
    if re.fullmatch(r"(skip|next)( (this|it|that))?( (song|track|tune|one))?( please)?|next( song| track| tune)?"
                    r"( please)?|skip (this|the) (song|track|tune)", t):
        return Intent("music", {"action": "next"})
    if re.fullmatch(r"(previous|last|go back( to the last)?)( song| track| tune)( please)?|play the (last|previous) "
                    r"(song|track)( again)?|back a (song|track)", t):
        return Intent("music", {"action": "previous"})
    if re.fullmatch(r"what('?s| is) (this|that|playing)( song| track| tune)?|what song is (this|that|playing)|"
                    r"who (sings|is singing|is) this( song)?|what('?s| is) this song called|"
                    r"who('?s| is) (this|that)( song| track)?( by)?|who('?s| is) (it|singing)( by)?", t):
        return Intent("music", {"action": "now_playing"})
    if re.fullmatch(r"(play |put on |give me )?(more|something|stuff|songs|music|another( song| one)?) (like|similar to) "
                    r"(this|that|it)( one| song| track)?( please)?|(play )?more of (this|that)( please)?", t):
        return Intent("music", {"action": "similar"})
    if re.fullmatch(r"(please )?(go|put (yourself|buddy)|take (yourself|buddy)) back to (the |your )?(last|previous|old|earlier|working) "
                    r"(version|update|release)( please)?|(please )?(roll ?back|undo)( (the|that|your))?( last| latest)? (update|version|release)"
                    r"( please)?|(please )?roll ?back( please)?", t):
        return Intent("rollback")
    if re.fullmatch(r"(turn |put |switch )?shuffle( mode)? off|(turn|switch) off( the)? shuffle|(stop|no more|don'?t) "
                    r"shuffl(e|ing)( it| them| this)?|unshuffle( it| this)?|(play|put) (it|them|this|that) (back )?in order",
                    t):
        return Intent("music", {"action": "unshuffle"})
    if re.fullmatch(r"(turn |put |switch )?shuffle( mode)?( on)?( please)?|(turn|switch|put) on( the)? shuffle|"
                    r"shuffle (it|this|that|them|these|the (music|songs?|playlist))( up)?( please)?|"
                    r"(play|put) (it|them|this|that) (on shuffle|in a random order|randomly)", t):
        return Intent("music", {"action": "shuffle"})
    m = (re.fullmatch(r"(?:play|put on|stick on|chuck on)(?: me)? (.+?) (?:on shuffle|shuffled|in a random order|randomly)"
                      r"(?: please)?", t)
         or re.fullmatch(r"shuffle (?:play )?((?:my|the) .+?|.+? (?:playlist|album))(?: please)?", t))
    if m:
        return Intent("music", {"action": "play", "query": m.group(1), "shuffle": True})
    m = re.fullmatch(r"(?:play|put on)(?: me)? the (?:song|track) (?:called )?(.+?)(?: please)?", t)
    if m:
        return Intent("music", {"action": "play", "query": m.group(1), "kind": "track"})
    m = re.fullmatch(r"(play|put on|stick on|chuck on)( me)? (.+?)( on spotify)?( please)?", t)
    if m and m.group(3) not in ("it", "that", "the music", "a game"):
        return Intent("music", {"action": "play", "query": m.group(3), **({"spotify": True} if m.group(4) else {})})
    return None


def _voice(t: str) -> Intent | None:
    """Switching between the voices saved in Controls > Voices."""
    t = re.sub(r"^(buddy|ok|okay|hey)[ ,]+", "", t)
    if re.fullmatch(r"(go back to |use |switch to |change to )?(your |the )?(previous|last|old|other) voice( again)?|"
                    r"(go )?back to (your |the )?(previous|last|old|other) voice", t):
        return Intent("voice", {"step": -1})
    m = re.fullmatch(r"(use|switch to|change to|go to|try) voice (number )?(\w+)", t)
    if m:
        n = words_to_digits(m.group(3))
        if n.isdigit():
            return Intent("voice", {"number": int(n)})
    if re.fullmatch(r"((can you |could you |please )?(change|switch|swap|cycle|rotate|try) (your |the |a |to (a |the )?)?"
                    r"(different |new |next |another )?voices?( please| again| now)?|(next|another|different|new) voice( please)?|"
                    r"(use|try) (a |another |the next )?(different |other |new )voice( please)?|change it up)", t):
        return Intent("voice", {"step": 1})
    m = re.fullmatch(r"(use|switch to|change to|go to|try) (the )?(.+?)(?:'s)? voice", t)
    if m and m.group(3) not in ("a", "your", "my", "different", "another", "new", "next", "other"):
        return Intent("voice", {"name": m.group(3)})
    return None


_MONEY = {"dollar": "USD", "pound": "GBP", "quid": "GBP", "sterling": "GBP", "euro": "EUR", "yen": "JPY", "buck": "USD"}
_NUM = r"(\d+(?:\.\d+)?)"
_SUMS = ((rf"{_NUM} ?(?:percent|per cent|%) of (?:£|\$)?{_NUM}", "{1} * {0} / 100"),
         (rf"{_NUM} (?:times|x|multiplied by) {_NUM}", "{0} * {1}"), (rf"{_NUM} (?:plus|add) {_NUM}", "{0} + {1}"),
         (rf"{_NUM} (?:minus|take away|subtract) {_NUM}", "{0} - {1}"), (rf"{_NUM} (?:divided by|over) {_NUM}", "{0} / {1}"),
         (rf"half of {_NUM}", "{0} / 2"), (rf"double {_NUM}", "{0} * 2"), (rf"{_NUM} squared", "{0} * {0}"))


def _digits(t: str) -> str:
    """"two hundred and forty" -> "240", "nought point nine" -> "0.9"."""
    d = re.sub(r"\b(?:nought|zero) point (\d)", r"0.\1", words_to_digits(t))
    d = re.sub(r"(\d+) point (\d+)\b", r"\1.\2", d)
    d = re.sub(r"\b(\d{1,2}|a) thousand(?:(?: and)? (?=\d))?", lambda m: ("1" if m[1] == "a" else m[1]) + " thousand ", d)
    d = re.sub(r"\b(\d{1,2}|a) hundred(?: and)?(?: (\d{1,2})\b)?",
               lambda m: str((1 if m[1] == "a" else int(m[1])) * 100 + int(m[2] or 0)), d)
    d = re.sub(r"(\d+) thousand\s+(?:and )?(\d{1,3})\b", lambda m: str(int(m[1]) * 1000 + int(m[2])), d)
    return re.sub(r"(\d+) thousand ?", lambda m: str(int(m[1]) * 1000) + " ", d).strip()


def _sum(t: str) -> str | None:
    """A sum said out loud and nothing else ("what's 15 percent of 240"): the sum to work out."""
    d = re.sub(r"^(?:what'?s|what is|what are|how much is|work out|do) ", "", _digits(re.sub(r"(\d),(\d{3})", r"\1\2", t)))
    for pattern, sum_ in _SUMS:
        m = re.fullmatch(pattern, d)
        if m:
            return sum_.format(*m.groups())
    return None


def _volume(t: str) -> Intent | None:
    t = re.sub(r"^(buddy|ok|okay|hey)[ ,]+|[ ,]+please$", "", t)
    m = re.fullmatch(r"(?:(?:that|it)(?:'?s| is)|the (?:music|song|sound)(?:'?s| is)|you(?:'?re| are)) "
                     r"(?:(?:a (?:little |bit )?)?(?:too )?|way too |far too |really |very |so )(loud|quiet)", t)
    if m and not re.fullmatch(r".*(?:'?s| is|'?re| are) (loud|quiet)", t):
        return Intent("volume", {"delta": -2 if m.group(1) == "loud" else 2})
    m = re.fullmatch(r"(?:turn (?:(?:it|that|the (?:music|song|sound)) (up|down)|(up|down) the (?:music|song|sound)))"
                     r"(?: a (?:bit|little))?", t)
    if m:
        return Intent("volume", {"delta": 2 if (m.group(1) or m.group(2)) == "up" else -2})
    if re.fullmatch(r"(turn (it|the volume) up|volume up|louder|speak up|increase( the)? volume|a bit louder)", t):
        return Intent("volume", {"delta": 2})
    if re.fullmatch(r"(turn (it|the volume) down|volume down|quieter|softer|lower( the)? volume|decrease( the)? volume|a bit quieter)", t):
        return Intent("volume", {"delta": -2})
    if re.fullmatch(r"(turn (it|the volume) (all the way up|up (to )?(the )?(full|max|maximum))|"
                    r"(full|max|maximum) volume|(set )?(the )?volume (to |at )?(the )?(full|max|maximum|highest))", t):
        return Intent("volume", {"level": 10})
    if re.fullmatch(r"(mute|mute (yourself|the volume))", t):
        return Intent("volume", {"level": 0})
    m = re.fullmatch(r"(?:(?:make|turn|bring|put|chuck|push|crank|take) (?:it|that|the (?:music|song|sound)) |"
                     r"(?:a )?(?:little )?bit )?(louder|quieter|softer)(?: a (?:bit|little))?|"
                     r"(?:make|turn|bring|put|chuck|push|crank|take) (?:it|that|the (?:music|song|sound|volume)) "
                     r"(up|down)(?: a (?:bit|little|notch))?|"
                     r"(?:bring|turn|put|take|chuck) (?:the )?volume (up|down)(?: a (?:bit|little|notch))?", t)
    if m:
        word = m.group(1) or m.group(2) or m.group(3)
        return Intent("volume", {"delta": 2 if word in ("louder", "up") else -2})
    # "turn it up to eight", "put it down to 3", "make it a five" (only with up/down/volume: "make it five" is a timer)
    m = re.fullmatch(r"(?:turn|put|set|bring|crank|take|move) (?:it|that|the (?:music|song|sound|volume)|this)"
                     r"(?: back)? (?:up|down) (?:to |at )(\d{1,2})", words_to_digits(t))
    if m and int(m.group(1)) <= 10:
        return Intent("volume", {"level": int(m.group(1))})
    # "volume 9", "go back to volume five", "I'm back to volume ten", "put the volume on three", "volume of 4"
    toks = words_to_digits(t).split()
    if "volume" in toks:
        i = toks.index("volume")
        before, after = toks[:i], toks[i + 1:]
        lead = {"go", "going", "come", "back", "to", "put", "set", "make", "turn", "bring", "move", "take", "it",
                "i'm", "im", "the", "at", "on", "up", "down", "now", "again", "my", "set"}
        mid = {"to", "at", "on", "of", "level", "the", "is", "be", "back"}
        while after and after[0] in mid:
            after = after[1:]
        if all(w in lead for w in before) and len(after) in (1, 4) and after[0].isdigit() and (
                len(after) == 1 or after[1:] == ["out", "of", "10"]):
            return Intent("volume", {"level": min(10, int(after[0]))})
    return None


def _weather(t: str) -> Intent | None:
    weathery = re.search(r"\b(weather|forecast|rain|raining|umbrella|temperature|how (hot|cold|warm)|"
                         r"sunny|snow|cold out|warm out|coat|jacket|windy|how windy|the wind|wind speed|gusts?|gusty|breezy|cloudy|"
                         r"clouds|cloud cover|overcast|what'?s it like (out|outside)|how'?s it looking (out|outside)|"
                         r"is it nice (out|outside))\b", t)
    if not weathery:
        return None
    if re.search(r"\b(oven|fridge|freezer|body|water|bath|room|cook|cooking|bake|baking|core|cpu|recipe)\b", t):
        return None  # "oven temperature", "bake at what temperature": not the weather
    if re.search(r"\b(wake|alarm|don'?t|do not)\b", t) or (
            re.search(r"\btell (me|you)\b.*\btomorrow\b|\btomorrow\b.*\btell (me|you)\b", t)
            and find_clock(words_to_digits(t))):
        return None  # "tomorrow at 8, tell me the weather": a job for later, so Claude sets it up (Dec 2026)
    # Any place ("in Paris", "for Manchester") and any day up to 10 days ahead.
    m = re.search(r"\b(?:in|for|at|over) (?!the (?:morning|afternoon|evening|week|weekend)\b|the next\b|my\b|here\b|"
                  r"today\b|tomorrow\b|tonight\b|this\b|next\b|a\b|\d)([a-z][a-z'. -]*?)"
                  r"(?= (?:today|tomorrow|tonight|this|next|on|over|for|at|in \d|in (?:a|one|two|three|four|five|six|"
                  r"seven|eight|nine|ten) days?|the weekend|the week)\b|$)", t)
    place = m.group(1).strip() if m else ""
    if place in ("the", "it", "there", "general", "a bit", "a while") or len(place) < 3:
        place = ""
    return Intent("weather", {"place": place, "when": t})


def _timer(t: str, now: datetime) -> Intent | None:
    if not re.search(r"\b(timer|countdown|count down)\b", t):
        return None
    if re.search(r"\b(cancel|stop|delete|remove|how long|left)\b", t):
        return None
    d = find_duration(words_to_digits(t))
    if not d:
        return None
    label = ""
    m = re.search(r"\b(?:a|an|the)\s+([a-z]+(?:\s[a-z]+)?)\s+timer\b", t)
    if m and not re.search(r"\d|minute|second|hour|min|sec", m.group(1)):
        label = m.group(1)
    return Intent("timer", {"seconds": d[0], "label": label})


def _reminder(t: str, now: datetime) -> Intent | None:
    if not re.search(r"\bremind me\b", t):
        return None
    digits = words_to_digits(t)
    what = ""
    m = re.search(r"\bremind me (?:to|about|that)\s+(.+?)(?=\s+(?:at|in|on|tomorrow|tonight|every|by)\b|$)", digits)
    if m:
        what = m.group(1)
    else:
        m = re.search(r"\b(?:to|about|that)\s+(.+)$", digits)
        if m:
            what = m.group(1)
    what = re.sub(r"\s+(at|in|on)\s*$", "", what).strip()
    if not what:
        return None
    what = re.sub(r"\bmy\b", "your", what)
    rest = digits.replace(what, " ")
    if re.search(r"\bin \d", rest):
        d = find_duration(rest)
        if d:
            return Intent("reminder", {"seconds": d[0], "text": what})
    clock = find_clock(rest)
    if clock:
        repeat = find_repeat(rest)
        date = None if repeat else find_date(rest, now)
        part = "am" if re.search(r"\bmorning\b", rest) else "pm" if re.search(r"\b(?:evening|afternoon|tonight|night)\b", rest) else ""
        if clock.meridiem is None and (date or repeat) and 1 <= clock.hour <= 7:
            clock.hour += 0 if part == "am" else 12  # "call mum tomorrow at 6" means the evening
            clock.meridiem = "am" if part == "am" else "pm"
        elif clock.meridiem is None and 1 <= clock.hour <= 11 and (part or date or repeat):
            # 22 Dec 2026: "tomorrow morning at eight o'clock" was set for 8 PM, because 8 PM was the next eight to come
            clock.meridiem = part or "am"
            clock.hour += 12 if part == "pm" else 0
        return Intent("reminder", {
            "time": resolve_clock(clock, now), "text": what, "repeat": repeat or [], "date": date})
    return None


def _alarm(t: str, now: datetime) -> Intent | None:
    wake = re.search(r"\bwake me( up)?\b", t)
    if not (re.search(r"\balarm\b", t) or wake):
        return None
    if re.search(r"\b(cancel|delete|remove|turn off|stop|disable|change|move|what|which|list|any)\b", t):
        return None
    if re.search(r"\b(?:make|push|put|bring|shift) (?:my|the|that|this)\b.*\b(?:later|earlier|back|forward)\b", t):
        return None  # "make my alarm half an hour later" changes one that's there
    if re.search(r"\bno alarms?\b|\b(did you|have you|didn'?t|don'?t(?! forget)|do not(?! forget))\b.*\b(alarm|wake)\b", t):
        return None  # Dec 2026: "No alarm." and "Did you set the alarm properly?" got "What time should I set it for?"
    digits = words_to_digits(t)
    if re.search(r"\bin \d", digits):
        d = find_duration(digits)
        if d:
            return Intent("alarm_in", {"seconds": d[0]})
    label = ""
    m = re.search(r"\b(?:called|named|labell?ed|label it)\s+(.+)$", digits)
    if m:
        label = m.group(1).strip()
        digits = digits[:m.start()]
    if re.search(r"\b(?:minutes?|hours?) (?:before|after|earlier|later)\b", digits):
        return None  # 22 Dec 2026: "an alarm for one hour before school" was set for one in the morning: Claude works it out
    clock = find_clock(digits)
    if not clock:
        return Intent("alarm_needs_time", {})
    repeat = find_repeat(digits)
    date = None if repeat else find_date(digits, now)
    # With a named day (or a repeat), "next occurrence" means nothing; alarms at 5-11 are mornings.
    morning = bool(wake) or "morning" in digits or bool(date or repeat)
    hhmm = resolve_clock(clock, now, prefer_morning=morning)
    return Intent("alarm", {"time": hhmm, "repeat": repeat or [], "label": label, "date": date})


# ---------- Plan S 3d: for a few seconds after music starts, these need no "hey buddy" ----------
_FOLLOW_UPS = (
    (r"(a (bit|little) )?(louder|turn (it|the (music|volume|sound)) up|volume up|crank it( up)?|up a (bit|little)|too (quiet|soft))",
     "louder"),
    (r"(a (bit|little) )?(quieter|softer|turn (it|the (music|volume|sound)) down|volume down|down a (bit|little)|too loud|"
     r"not so loud)", "quieter"),
    (r"who('?s| is| was) (this|that|it)( song| track)?( by)?|who('?s| is) (singing|playing)( this)?|who sings this|"
     r"what('?s| is) (this|that)( song| track| tune)?|what song is (this|that)|what('?s| is) playing", "what's this"),
    (r"(play |put on |give me )?(more|something|stuff|songs|music|another( song| one)?) (like|similar to) "
     r"(this|that|it)( one| song| track)?|(play )?more of (this|that)", "more like this"),
    (r"(no )?(not this( one| song)?|the other one|another one|another song|something else|play something else|"
     r"skip (this|it)( one| song| track)?|next( one| song| track)?|i don'?t like (this|it)|not (this|that) one)", "next song"),
    (r"(i )?(like|love) (this|it)( song| one| track)?|this is (good|great|nice|brilliant)|nice one|"
     r"(add|save) (this|it)( song| one| track)? (to )?(my )?(likes|favou?rites)", "favourite this song"),
)


def music_follow_up(text: str) -> str:
    """A short thing said just after music starts that is plainly about the music ("louder", "who's this by", "no, the other
    one", "more like this", "like this"). Returns the plain command to carry out ("louder", "next song", ...), or "" when
    it's anything else. Only used in the few seconds after a song starts, so ordinary talk is never mistaken for it."""
    t = strip_wake(text or "").lower()
    t = " ".join(re.sub(r"[.!?,]+", " ", t).split())
    t = re.sub(r"^(okay|ok|oh|um+|uh+|ah|erm|so|yeah|no|please|and|hey)\b ?", "", t) if not re.match(
        r"no (not|the other|another|something)", t) else t
    t = re.sub(r"( please| thanks| thank you)$", "", t).strip()
    if not t or len(t.split()) > 7:
        return ""
    for pattern, command in _FOLLOW_UPS:
        if re.fullmatch(pattern, t):
            return command
    return ""
