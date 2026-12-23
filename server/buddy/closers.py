"""The filler on the end of an answer: "What can I do for you?", "Anything else?".

Dec 2026: Buddy kept finishing with a question it didn't need answered, so the light stayed on and it waited for a
reply nobody had to give. Every one of those was
also paid for in voice credits. These lines are dropped before they're said, and they never count as Buddy asking
something. A real question ("What time should I set it for?") is left alone.

An offer ("Want a longer one next?", "Shall I read the rest?") is said, but it isn't a question that needs an answer:
Buddy listens quietly for a moment (soft listening, in hub.py), with no light, in case the answer is yes.
"""
from __future__ import annotations

import re

_FILLER = re.compile(
    r"^\W*(?:so,?\s+|anyway,?\s+|right,?\s+|well,?\s+)?(?:"
    r"what can i (?:do|help) (?:you )?(?:with|for you)(?: (?:today|now|next))?|"
    r"what can i do for you(?: (?:today|now|next))?|"
    r"how can i help(?: you)?(?: (?:today|now|next))?|"
    r"what(?:'s| is) on your mind(?: (?:today|now))?|"
    r"what(?:'s| is) up(?: (?:next|then))?|"
    r"what(?:'s| is) the plan(?: (?:today|now|then))?|"
    r"what are you up to(?: (?:today|now|then))?|"
    r"what do you (?:fancy|need|reckon)(?: (?:today|now|next|doing))?|"
    r"anything else(?: (?:i can (?:do|help with)|you (?:need|want|fancy)|on your mind|for me))?(?: (?:today|now))?|"
    r"(?:is there )?anything (?:i can (?:do|help with)|you need)(?: (?:today|now))?|"
    r"need anything else|"
    r"how(?:'s| is) (?:your|the) day (?:going|been)(?: so far)?|"
    r"how are you (?:doing|getting on)(?: (?:today|now))?"
    r")(?:,?\s+(?:wells|mate|then|pal))?\W*$", re.I)

_OFFER = re.compile(r"^\W*(?:or\s+|and\s+|so\s+)?(?:want(?: me)? to|do you want(?: me)? to|want (?:a|another|the|some)|"
                    r"fancy|shall i|should i|would you like|like me to|how about|maybe|i can .* if you (?:want|like)|"
                    r"happy to|let me know)\b", re.I)

_SENTENCES = re.compile(r"[^.!?]+[.!?]+[\"')\]]*|[^.!?]+$")


# Commentary on how it's looking for the answer, which they don't need (Dec 2026: "I can't see that at first glance,
# let me search deeper"). Only short sentences that are nothing but that; anything with an answer in it stays.
_NARRATION = re.compile(
    r"^\W*(?:(?:hmm|ok(?:ay)?|right|ah|so|alright|sure),?\s+)*(?:"
    r"(?:let me|i'?ll|i will|i'?m going to|i'?m gonna|going to|just going to|i need to|give me a (?:sec|second|moment),?"
    r"(?:\s+(?:and|while))?\s+i'?ll)\s+(?:just\s+)?(?:have a |take a |do a )?(?:(?:quick|proper|closer|better|deeper|"
    r"wider|another|second|bit of a|little)\s+)*(?:look|search|dig|check|hunt|try|go|rummage|scan)"
    r"(?:\s+(?:a bit|a little|a tad|some))?(?:\s+(?:deeper|further|harder|more|properly|again|around|online|the web|on the web|for (?:it|that|them|this)|"
    r"into (?:it|that|this)|it up|that up|up)){0,3}|"
    r"(?:let me|i'?ll|i will|i'?m going to)\s+(?:just\s+|now\s+)?(?:have a look|look|search|find) (?:for|you) .+|"
    r".{0,60}\b(?:at first glance|straight off|straight away|first try|right away|on the first go)\b.{0,40}|"
    r".{0,40}\b(?:search|dig|look) (?:deeper|further|harder|more widely)\b.{0,40}|"
    r"(?:i'?m )?(?:not|still not) (?:finding|seeing) (?:it|that|anything) (?:yet|straight away)|"
    r"i (?:can'?t|couldn'?t|don'?t) (?:see|find|spot) (?:it|that|anything) (?:yet|straight away|at first)"
    r")(?:,?\s+(?:wells|mate|then))?\W*$", re.I)


def is_narration(sentence: str) -> bool:
    """A sentence that only says how Buddy is searching ("let me dig a bit deeper"), with no answer in it."""
    s = (sentence or "").strip()
    return len(s.split()) <= 30 and bool(_NARRATION.match(s))


# Dec 2026: "That sounds like it was meant for someone else, so I'll stay out of it", out loud, to a room that wasn't talking
# to it. Answering in order to say it isn't answering is the opposite of staying quiet.
_STAYS_OUT = re.compile(
    r"\b(?:(?:meant|said|aimed|intended) for (?:someone|somebody) else|(?:not|\w+n't|never) (?:\w+ ){0,4}(?:meant |aimed |intended )?(?:for|to) me\b(?! to)|"
    r"who that was for|chatting (?:away )?to (?:someone|somebody) else|"
    r"i'?ll (?:just )?(?:stay|keep) (?:quiet|out of it)(?: (?:on|unless|until|then)\b.*)?|i only take orders from|i'?m only taking orders from)", re.I)
_ABOUT_LISTENING = re.compile(r"\b(?:buddy|quiet|shut up|shush|listen\w*|hear|heard|answer\w*|respond\w*|stop talking|talking to you|speaking to you|for you|to you|"
                              r"interrupt\w*|butt in|did you|do you|are you|were you|why)\b", re.I)


def stays_out(reply: str, heard: str) -> bool:
    """A reply that only says it won't reply. Not when they were talking about Buddy, or asked it to be quiet."""
    return bool(_STAYS_OUT.search((reply or "")[:220])) and not _ABOUT_LISTENING.search(heard or "")


def drop_narration(text: str) -> str:
    """The answer without its searching commentary. A reply that was only that is kept."""
    parts = [p for p in _SENTENCES.findall(text or "") if p.strip()]
    kept = [p for p in parts if not is_narration(p)]
    if not kept or len(kept) == len(parts):
        return text
    return " ".join(p.strip() for p in kept)


def is_filler(sentence: str) -> bool:
    """A closing line that asks nothing that needs answering."""
    return bool(_FILLER.match((sentence or "").strip()))


def drop_filler(text: str) -> str:
    """The answer without its filler lines. Never returns nothing: a reply that was only filler is kept."""
    parts = [p for p in _SENTENCES.findall(text or "") if p.strip()]
    kept = [p for p in parts if not is_filler(p)]
    if not kept or len(kept) == len(parts):
        return text
    return " ".join(p.strip() for p in kept)


_TRAILING_OFFER = re.compile(
    r"^\W*(?:(?:so|and|or|anyway|if you (?:like|want))\b,?\s+)*(?:(?:do you |d'?you )?want (?:me to|a|an|another|some|more|the)\b|"
    r"(?:shall|should) i\b|would you like (?:me to|a|an|another|some|more|to hear)\b|like me to\b|fancy (?:a|an|another|some|hearing)\b|"
    r"let me know (?:if|when|what)\b|(?:just )?(?:say|shout|give me a shout) if\b|(?:i'?m )?happy to\b|"
    r"i can (?:also )?[^.?!]{3,80}\bif you(?:'d)? (?:want|like|fancy)\b)", re.I)
# Asked before something that can't be undone, or that reaches someone else: that question is needed.
_NEEDS_YES = re.compile(r"\b(delete|clear|wipe|forget|cancel|remove|send|text|email|call|ring|book|buy|pay|order|post|reset|"
                        r"restart|commit|push|switch off|turn off|carry on|keep going|change)\b", re.I)


def is_offer(sentence: str) -> bool:
    """"Want me to look into that?": an offer nobody asked for. (He asked for these to stop, Dec 2026.)"""
    s = (sentence or "").strip()
    return bool(_TRAILING_OFFER.match(s)) and not _NEEDS_YES.search(s)


def drop_offers(text: str) -> str:
    """The answer without the offers on its end. An answer that is only an offer is kept."""
    parts = [p.strip() for p in _SENTENCES.findall(text or "") if p.strip()]
    n = len(parts)
    while n > 1 and is_offer(parts[n - 1]):
        n -= 1
    return text if n == len(parts) else " ".join(parts[:n])


def last_sentence(text: str) -> str:
    parts = [p.strip() for p in _SENTENCES.findall(text or "") if p.strip()]
    return parts[-1] if parts else ""


def asks(text: str) -> bool:
    """Does the answer end with a question that needs an answer (not filler, not just an offer)?"""
    last = last_sentence(drop_filler(text))
    return last.endswith("?") and not is_filler(last) and not _OFFER.match(last)


def offers(text: str) -> bool:
    """Does it end with an offer ("Want a longer one next?")? Then Buddy listens softly, in case it's a yes."""
    last = last_sentence(drop_filler(text))
    return last.endswith("?") and bool(_OFFER.match(last))


# Plan S 4c: not every reply opens with their name ("Wells, the capital is Canberra."). It is said when it means something
# (a greeting, someone being cheered up, a set line), never as a habit on the front of an answer.
def drop_name_opener(text: str, name: str) -> str:
    """The answer without a habitual "Wells," / "Right, Wells," / "Alright Wells -" on the front. Left alone when
    nothing else is said ("Wells!") or the name is part of the sentence ("Wells is the one who asked")."""
    if not name or not text:
        return text
    m = re.match(r"^\s*(?:(?:right|ok(?:ay)?|alright|well|so|hey|hi|look|listen|sure|yes|yeah)[,!.]?\s+)?"
                 + re.escape(name) + r"\s*[,!.:\-–—]+\s+(?=\S)", text, re.I)
    if not m:
        return text
    rest = text[m.end():]
    return rest[:1].upper() + rest[1:] if rest else text
