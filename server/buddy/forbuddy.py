"""One "was that for Buddy?" decision (Plan S, phase 2d).

Before, three separate places each looked at part of the evidence: the wake score (`wakeguard.decide_wake` /
`decide_words`), the stray-word check (`brain._stray`) and the Claude judge (`hub._start_judge`). Now the evidence is
gathered once, into `Clues`, and one pair of functions decides, so the answer ("wake", "answer", "ignore" or "judge":
ask Claude) and its reason always come from the same place. Every decision is written to `wake_log.jsonl` with the
clues it used, shown on /wakes, and the labels Wells taps there tune the "sure" threshold (`tuned_sure_at`).

Plain code, nothing leaves the Mac. The wording rules stay in `wakeguard.py`; this module adds the clues around them.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

from . import intents, wakeguard
from .listening import looks_like_answer, plainly_a_request

LOUD_DB = -38.0            # the music we send is at least this loud (RMS, dB full scale): the room is noisy
LOW_CONF_REQUEST = 0.40    # the ears' average per-word confidence: under this even a request-shaped line is a guess
LOW_CONF_OTHER = 0.60      # ... and under this a line that isn't plainly a request is a guess
LOW_CONF_QUIET = 0.30      # without music: only a really shaky line (it's usually the mic's, not the room's, fault)
WEAK_WAKE = 0.50           # under this, nearly every "hey buddy" is a noise: the words have to say so themselves
FRAGMENT_WORDS = 7         # a few words that ask for nothing, in a voice Buddy doesn't know: the room
MIN_LABELS = 25            # tuning needs this many labelled wakes, with at least MIN_EACH of both kinds
MIN_EACH = 5
MAX_SHIFT = 0.08           # and moves the threshold at most this far from what the settings say


@dataclass
class Clues:
    """Everything known about one "hey buddy" (or a line that might be for Buddy)."""
    score: float | None = None        # the wake word detector's score
    quiet: bool | None = None         # was the room quiet just before
    music: bool = False               # is music playing
    music_db: float | None = None     # how loud the music we send is
    voice: bool | None = None         # a voice Buddy knows? None: voice ID off or knows nobody yet
    buddy_spoke_s: float | None = None  # seconds since Buddy last spoke
    asked: bool = False               # Buddy's last words were a question
    is_request: bool | None = None    # the words are a question or an instruction
    confidence: float | None = None   # the ears' own confidence in the words (0 to 1)

    def as_dict(self) -> dict:
        return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in asdict(self).items()
                if v is not None and not (v is False and k in ("music", "asked"))}

    @property
    def loud_music(self) -> bool:
        return self.music and (self.music_db is None or self.music_db >= LOUD_DB)


@dataclass
class Decision:
    verdict: str                      # "wake" | "listen_*" | "ignore" | "answer" | "judge" | "ask_again"
    reason: str
    clues: dict


def is_request(text: str) -> bool:
    """The words (after "hey buddy") are an instruction or question Buddy has a rule for, or that read like one."""
    t = intents.strip_wake((text or "").strip()).strip()
    if not t:
        return False
    return plainly_a_request(t) or _has_rule(t)


def _has_rule(t: str) -> bool:
    from datetime import datetime
    try:
        return intents.match(t, datetime.now()) is not None
    except Exception:  # noqa: BLE001 - a rule that can't read it just doesn't count
        return False


# ---------- the moment the wake word fires ----------
def decide_wake(c: Clues, mood: wakeguard.Mood, *, sure_at: float = wakeguard.SURE, speaking: bool = False) -> Decision:
    action, reason = wakeguard.decide_wake(float(c.score or 0), bool(c.quiet), mood, sure_at=sure_at,
                                           speaking=speaking, music=c.music)
    if action.startswith("listen") and c.asked and c.buddy_spoke_s is not None and c.buddy_spoke_s < 10:
        # Buddy had just asked something and a "hey buddy" followed: they're answering, not a TV.
        return Decision("wake", reason + "; Buddy had just asked a question", c.as_dict())
    return Decision(action, reason, c.as_dict())


# ---------- once the words are known ----------
def decide_words(kind: str, text: str, c: Clues, mood: wakeguard.Mood) -> Decision:
    """After a silent listen: "answer", "ignore" or "judge" (ask Claude Haiku: only when the clues can't settle it)."""
    t = (text or "").strip()
    if c.is_request is None:
        c.is_request = is_request(t)
    verdict, reason = wakeguard.decide_words(kind, t, known_voice=c.voice, mood=mood)
    if verdict == "judge":
        if c.voice and c.is_request:
            verdict, reason = "answer", "your voice, and the words were a request"
        elif c.asked and c.buddy_spoke_s is not None and c.buddy_spoke_s < 20 and looks_like_answer(t):
            verdict, reason = "answer", "Buddy had just asked, and this was an answer"
        elif c.score is not None and c.score < WEAK_WAKE:
            # Dec 2026, five days of it: about 1,700 hits this faint, some 23 of them real, and every real one had
            # "buddy" in the words. Claude was asked about the rest, and now and then said yes to the room.
            verdict, reason = "ignore", f"only a faint maybe ({c.score:.2f}), and the words didn't have \"hey buddy\" in them"
        elif c.voice is False and not c.is_request and len(t.split()) < FRAGMENT_WORDS:
            verdict, reason = "ignore", "a few words that asked for nothing, in a voice I don't know"
    return Decision(verdict, reason, c.as_dict())


# ---------- over loud music: was it heard properly? ----------
def ask_again(c: Clues, text: str, *, always: bool = False) -> bool:
    """The ears weren't sure what was said (Plan S 2c): combine their confidence with the music and with whether the
    words even make sense as a request. A plain "stop" or "off" never asks again."""
    if c.confidence is None or always or not (text or "").strip():
        return False
    if c.is_request is None:
        c.is_request = is_request(text)
    if c.music:
        limit = LOW_CONF_REQUEST if c.is_request else LOW_CONF_OTHER
    else:
        limit = LOW_CONF_QUIET
    return c.confidence < limit


def sorry_line(c: Clues) -> str:
    return "Sorry, the music was loud. Say that again?" if c.music else "Sorry, I didn't catch that. Say that again?"


# ---------- tuning from the labels ----------
def tuned_sure_at(labelled: list[dict], default: float) -> float:
    """The "clear hey buddy" threshold that would have answered the most real calls and the fewest wrong ones among
    the wakes Wells labelled on /wakes. Too few labels (or only one kind): the setting is left as it is."""
    rows = [(float(e["score"]), e.get("label") == "for_buddy") for e in labelled
            if e.get("score") is not None and e.get("label") in ("for_buddy", "not_for_buddy")
            and e.get("kind") != "follow-up"]
    yes, no = sum(1 for _, y in rows if y), sum(1 for _, y in rows if not y)
    if len(rows) < MIN_LABELS or yes < MIN_EACH or no < MIN_EACH:
        return default
    best, best_cost = default, None
    lo, hi = max(0.5, default - MAX_SHIFT), min(0.97, default + MAX_SHIFT)
    steps = int(round((hi - lo) / 0.01))
    for i in range(steps + 1):
        thr = round(lo + i * 0.01, 2)
        wrong = sum(1 for sc, y in rows if sc >= thr and not y)   # answered something that wasn't for Buddy
        missed = sum(1 for sc, y in rows if sc < thr and y)       # didn't wake for a real call
        cost = wrong * 1.0 + missed * 1.5
        if best_cost is None or cost < best_cost - 1e-9 or (abs(cost - best_cost) < 1e-9 and abs(thr - default) < abs(best - default)):
            best, best_cost = thr, cost
    return best


def clues_text(c: dict | None) -> str:
    """The clues, in a line for the /wakes page."""
    if not c:
        return ""
    bits = []
    if c.get("score") is not None:
        bits.append(f"wake score {c['score']}")
    if c.get("music"):
        bits.append("music on" + (f" ({c['music_db']} dB)" if c.get("music_db") is not None else ""))
    if "voice" in c:
        bits.append("your voice" if c["voice"] else "a voice I don't know")
    if c.get("asked"):
        bits.append("I had just asked something")
    elif c.get("buddy_spoke_s") is not None:
        bits.append(f"I spoke {c['buddy_spoke_s']:.0f} s ago")
    if c.get("is_request") is not None:
        bits.append("a request" if c["is_request"] else "not a request")
    if c.get("confidence") is not None:
        bits.append(f"{int(c['confidence'] * 100)}% sure of the words")
    return ", ".join(bits)
