"""The conversation brain: fast-path intents first, then Claude Haiku with tools.

- Common commands never touch the model (intents.py), so they're instant and free.
- Action tools (alarms, memory, volume) are confirmed with our own sentence instead of a
  second model call; only questions go through a follow-up call, with a short history.
- Haiku answers quickly by default. For long writing, planning or tricky reasoning it can
  think much harder, but only after asking ("Want me to have a proper think?"), unless
  the user already asked it to think hard.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from . import intents, loudness, timing
from .alarms import DAY_NAMES, AlarmStore, human_duration, ordinal, spoken_time
from .config import Settings
from .llm import LLMError, parse_json_loose
from .memory import MemoryManager, MemoryStore
from .music import MusicError
from .timeparse import find_clock, find_date, find_repeat, resolve_clock, words_to_digits
from .weather import WMO, Weather

log = logging.getLogger("buddy.brain")

# Asking for it counts as permission: no need to ask "shall I think hard?" first.
THINK_REQUEST = re.compile(
    r"\b(think (harder|hard|properly|carefully|it through|about (it|this|that) properly)|"
    r"have a (proper |good |real )?think|take your time|use your big brain|really think)\b", re.I)
YES = re.compile(r"^\W*(yes|yeah|yep|yup|sure|please|go on|go for it|do it|ok(ay)?|alright|why not|"
                 r"go ahead|definitely|of course|think (about it|hard)|yes please)\b", re.I)
NO = re.compile(r"^\W*(no|nah|nope|don'?t|quick(ly)?|just (tell|give|answer)|short (answer|version)|"
                r"not now|no thanks?)\b", re.I)
# Said out loud while Buddy goes off to do something slow, so it never just goes quiet.
WHILE_I = {
    "retry": ["Hmm, couldn't find that straight off. Let me have a dig.", "Not finding it yet, give me a sec.",
              "Hang on, let me try that another way."],
    "search": ["One sec, I'll look that up.", "Give me a sec, I'll check.", "Hang on, let me have a look.",
               "Two secs, I'll find out.", "Let me check that for you."],
    "think": ["One sec.", "Hmm, one sec.", "One sec, let me think.", "Good question. One sec."],
}


# A quick try that came back empty-handed: worth a proper go (other wordings, the web, thinking).
QUICK_FAIL = re.compile(r"\b(couldn'?t|can'?t|didn'?t|could not|cannot) (find|see|work out|get)\b|"
                        r"hasn'?t started|not sure how|no results|nothing (came up|found)", re.I)
# ...but not setup problems, which another try won't fix.
SETUP_PROBLEM = re.compile(r"isn'?t (set up|connected)|premium|my speaker|update buddy|settings|api key|"
                           r"music folder'?s empty|switched off", re.I)


_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine"}
_PICKS = {"one": 1, "won": 1, "first": 1, "1": 1, "two": 2, "to": 2, "too": 2, "second": 2, "2": 2, "three": 3,
          "third": 3, "3": 3, "four": 4, "for": 4, "fourth": 4, "4": 4, "five": 5, "fifth": 5, "5": 5, "six": 6,
          "sixth": 6, "6": 6, "seven": 7, "7": 7, "eight": 8, "8": 8, "nine": 9, "9": 9}


def _number_pick(text: str) -> int | None:
    """ "two", "the second one", "number 2", "sound three please" -> 2, 2, 2, 3."""
    for w in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if w in _PICKS and not (w in ("to", "too", "for") and len(text.split()) > 2):
            return _PICKS[w]
    return None


def quick_failed(text: str) -> bool:
    return bool(text and QUICK_FAIL.search(text) and not SETUP_PROBLEM.search(text))


async def say_while(ctx: dict, kind: str) -> None:
    """Speak a short "one sec" line once per turn, if the caller can (ctx["say"])."""
    say = ctx.get("say")
    if say and not ctx.get("said_while"):
        ctx["said_while"] = True
        await say(random.choice(WHILE_I[kind]))


# Ready-made replies that get reworded by Claude so they don't always sound the same. Not:
# Claude's own answers (already natural), "say that again" (must repeat exactly), long lists, silence.
MISMATCH = "WRONG_ANSWER"  # what the rewording step says when a quick answer doesn't fit the question
# Rewording costs a Claude call (about a second), so since Dec 2026 only the weather is reworded: it's the one quick
# answer that can miss the question (asked about tomorrow, got today), which the rewording step catches. The rest
# (alarms, timers, thanks, the time...) are said as written, at once.
REWORD = {"weather"}
# Fact-checking costs another call (1-2 s). Only answers to real questions get it, not chat or commands
# ("say hello", "one more time", "check the speed").
FACT_QUESTION = re.compile(
    r"\?|^(?:(?:um+|uh+|er+|okay|ok|so|right|and|hey buddy|buddy|well|yeah|nice)[,.]?\s+)*"
    r"(?:who|what|what's|whats|when|where|which|why|how|is|are|was|were|does|do|did|can|could|will|would|has|have|"
    r"tell me|explain)\b", re.I)

# Notes Buddy writes when an answer came from its own records rather than general knowledge.
OWN_RECORD_NOTE = re.compile(r"saved timetable|school portal|their homework|my reminders|their settings", re.I)
# Words that point back at what was just said.
FOLLOW_ON = re.compile(r"\b(that|those|these|this|it|them|then|there|order|after|before|first|last|next|again)\b",
                       re.I)

# Buddy saying it has rung or messaged someone. Only true if contact_someone ran (and they then said yes).
SEND_CLAIM = re.compile(r"\b(calling|ringing|phoning|dialling|texting|messaging|emailing)\b.{0,40}\bnow\b|"
                        r"\b(i'?ve|i have|i) (just )?(sent|called|rung|rang|texted|messaged|emailed|put the call|"
                        r"sent the request)\b|\b(message|text|email|call) (is |has been |was )?(sent|on its way|"
                        r"going through|put through)\b", re.I)
# "call Nokia", "can you ring my dad?": no need to ask Claude, and nothing for it to get wrong.
CALL_REQUEST = re.compile(r"^(?:(?:um+|uh+|er+|okay|ok|so|now|right|and|thanks?|thank you|hey buddy|buddy|please|"
                          r"can you|could you|will you|would you)[,.!]?\s+)*(?:call|ring|phone)\s+(?:up\s+)?"
                          r"(.{2,40}?)(?:\s+(?:for me|please|now|up))*[.?!]*$", re.I)

# "text Nokia hello", "message my dad I'm on my way": who, then what, with no need for Claude.
TEXT_REQUEST = re.compile(r"^(?:(?:um+|uh+|er+|okay|ok|so|now|right|and|thanks?|thank you|hey buddy|buddy|please|"
                          r"can you|could you|will you|would you)[,.!]?\s+)*(?:send (?:a )?(?:text|message) to|"
                          r"text|message)\s+(.+)$", re.I)
TEXT_JOIN = re.compile(r"^(?:saying|to say|that says|that|and say|say|:|,)\s+", re.I)

OVERHEARD_KEEP_S = 10 * 60  # lines heard for someone else, kept so Buddy knows another person's there

THINK_OFFER = "That's a meaty one. It'll take a few more seconds, but want me to have a proper think about it?"


@dataclass
class Reply:
    text: str
    actions: list[dict] = field(default_factory=list)
    follow_up: bool = False
    model: str = ""
    intent: str = ""
    ms: int = 0
    streamed: bool = False  # this text was already spoken as Claude wrote it


# The conversation, like a chat app: everything said goes to Claude every turn. The newest SEND_MESSAGES lines word
# for word; older lines are folded into a running summary (never just dropped). A conversation ends after
# CONVERSATION_IDLE_S of quiet: it's then summarised into `earlier`, kept for EARLIER_KEEP_S, so "the tennis thing
# from this afternoon" still makes sense. Saved to disk, so a restart (Update Buddy) doesn't wipe it.
# Before Dec 2026 it kept 8 lines, sent 6, and wiped everything after 10 quiet minutes or a restart: Buddy asked
# "which day?" right after being told.
SEND_MESSAGES = 40
COMPACT_AT = 60        # this many lines: fold the oldest COMPACT_CHUNK into the summary
COMPACT_CHUNK = 20
CONVERSATION_IDLE_S = 30 * 60
EARLIER_KEEP_S = 12 * 3600
SUMMARY_PROMPT = """You keep notes for {name}, {user}'s voice assistant, about a conversation between them, so {name} can
carry on without forgetting anything. Write a compact summary in the third person ("{user} asked...", "{name} said...").
Keep every concrete detail: what was asked for and why, answers given, decisions, names, places, dates, days, times,
numbers, preferences stated, things {name} started or promised to do and how they went, and any question still open.
Merge it with the earlier notes if there are any, newest last. No preamble. At most {words} words."""


@dataclass
class Conversation:
    history: list[dict] = field(default_factory=list)  # user/assistant only, for context (each has "t", a timestamp)
    transcript: list[dict] = field(default_factory=list)  # whole session, for memory learning
    last_active: float = field(default_factory=time.time)
    last_reply: str = ""
    pager: int | None = None
    pending: dict | None = None
    clear_requested: float = 0.0
    dropped: list[str] = field(default_factory=list)
    cooking: str = ""  # the dish, while cooking mode is on
    last_intent: str = ""  # what the last reply was (e.g. timetable, so "say that slowly" repeats it)
    strays: list[float] = field(default_factory=list)  # when stray words were heard (for "I'll leave you to it")
    interrupted: str = ""  # the rest of an answer that got cut off, for "carry on"  # topics the user asked Buddy to leave alone
    summary: str = ""  # the older part of this conversation, summarised (the newest lines are kept word for word)
    earlier: list[dict] = field(default_factory=list)  # finished conversations: {"t": when it ended, "summary": ...}
    path: object = None  # where it's saved (data/conversation.json), set by the hub
    compacting: bool = False

    def add(self, role: str, content: str, note: str = "", speaker: str = "") -> None:
        """note: private background for later turns (e.g. "I searched the web for ..."), never spoken.
        speaker: who said it, when Buddy knew their voice (several people can talk to Buddy)."""
        if not content:
            return
        self.history.append({"role": role, "content": content, "t": time.time(), **({"note": note} if note else {}),
                             **({"speaker": speaker} if speaker else {})})
        self.history = self.history[-200:]  # a safety cap: the summary normally keeps it well under this
        self.transcript.append({"role": role, "content": f"[{speaker}] {content}" if speaker else content})
        self.last_active = time.time()
        if role == "assistant":
            self.last_reply = content  # also lines said by a job or an announcement, so "that" means the right thing
        self.save()

    def recent_lines(self, n: int = 6) -> list[str]:
        """The last few lines, as "Wells: ..." / "Buddy: ...", for quick checks that need the context."""
        return [f'{"Buddy" if m["role"] == "assistant" else (m.get("speaker") or "User")}: {m["content"][:200]}'
                for m in self.history[-n:]]

    def context_lines(self, n: int = 12) -> str:
        """The last lines with Buddy's private notes (where an answer came from), for helpers like the fact-checker
        that must see the conversation just as the main model does."""
        return "\n".join(f'{"Buddy" if m["role"] == "assistant" else (m.get("speaker") or "User")}: {m["content"][:400]}'
                         + (f' [Buddy\'s note: {m["note"][:400]}]' if m.get("note") else "")
                         for m in self.history[-n:])

    def leans_on_records(self, text: str, n: int = 4) -> bool:
        """A follow-up ("in what order?", "and after that?") to an answer Buddy read from its own records
        (their timetable, their school portal): nothing on the web can check it."""
        recent = [m for m in self.history[-n:] if m["role"] == "assistant"]
        if not any(OWN_RECORD_NOTE.search(m.get("note", "")) for m in recent):
            return False
        return len(text.split()) <= 8 or bool(FOLLOW_ON.search(text))

    def earlier_text(self, now: float | None = None) -> str:
        now = now or time.time()
        keep = [e for e in self.earlier if now - e["t"] < EARLIER_KEEP_S]
        return "\n".join(f'[ended {datetime.fromtimestamp(e["t"]).strftime("%H:%M")}] {e["summary"]}' for e in keep)

    def end(self, summary: str) -> None:
        """The conversation's over (a long quiet): keep its summary for later, start afresh."""
        if summary:
            self.earlier.append({"t": time.time(), "summary": summary})
        self.earlier = [e for e in self.earlier if time.time() - e["t"] < EARLIER_KEEP_S][-6:]
        self.history, self.summary, self.pending = [], "", None
        self.save()

    # ---------- kept on disk, so a restart doesn't make Buddy forget mid-conversation ----------
    def save(self) -> None:
        if not self.path:
            return
        try:
            from pathlib import Path
            p = Path(self.path)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"history": self.history, "summary": self.summary, "earlier": self.earlier,
                                       "last_active": self.last_active, "last_reply": self.last_reply,
                                       "dropped": self.dropped}))
            tmp.replace(p)
        except Exception as e:  # noqa: BLE001 - never lose a turn over saving
            log.warning("couldn't save the conversation: %s", e)

    @classmethod
    def load(cls, path) -> "Conversation":
        conv = cls(path=path)
        try:
            from pathlib import Path
            d = json.loads(Path(path).read_text())
        except Exception:  # noqa: BLE001 - no file yet, or unreadable: start afresh
            return conv
        now = time.time()
        conv.earlier = [e for e in d.get("earlier", []) if now - e.get("t", 0) < EARLIER_KEEP_S]
        conv.dropped = list(d.get("dropped", []))
        if now - float(d.get("last_active", 0)) < CONVERSATION_IDLE_S:
            conv.history = list(d.get("history", []))
            conv.summary = d.get("summary", "")
            conv.last_active = float(d["last_active"])
            conv.last_reply = d.get("last_reply", "")
        return conv


TOOLS = [
    {"type": "function", "function": {
        "name": "set_alarm", "description": "Set an alarm (rings until stopped).",
        "parameters": {"type": "object", "properties": {
            "time": {"type": "string", "description": "24h local time HH:MM"},
            "repeat": {"type": "string", "description": "none, daily, weekdays, weekends, or days like 'mon,wed'"},
            "date": {"type": "string", "description": "YYYY-MM-DD, only for a one-off on a specific day"},
            "label": {"type": "string"},
            "sound": {"type": "integer", "description": "alarm sound number, only if the user said one"}},
            "required": ["time"]}}},
    {"type": "function", "function": {
        "name": "set_timer", "description": "Start a countdown timer.",
        "parameters": {"type": "object", "properties": {
            "seconds": {"type": "integer"}, "label": {"type": "string"}}, "required": ["seconds"]}}},
    {"type": "function", "function": {
        "name": "set_reminder", "description": "Remind the user of something, at a time or after a delay.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "what to remind them, e.g. 'take the bins out'"},
            "time": {"type": "string", "description": "24h local HH:MM"},
            "date": {"type": "string", "description": "YYYY-MM-DD"},
            "repeat": {"type": "string"},
            "in_seconds": {"type": "integer"}}, "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "contact_someone", "description": "Email, text or phone one of the user's contacts. "
        "Call it straight away, without asking 'shall I send it?' yourself: the tool reads the message back "
        "and asks, and only sends when they say yes. The message is the user's "
        "own words (fix only plain mishearings, and turn 'tell him I'm late' into 'I'm running late'). If they "
        "haven't said who, or what to say, ask first (name the contacts you have).",
        "parameters": {"type": "object", "properties": {
            "how": {"type": "string", "enum": ["text", "email", "call"]},
            "who": {"type": "string", "description": "as they said it: 'dad', 'my father', 'Emma'"},
            "message": {"type": "string", "description": "what to send (not for a call)"},
            "subject": {"type": "string", "description": "email subject: a few words, if they didn't give one"}},
            "required": ["how", "who"]}}},
    {"type": "function", "function": {
        "name": "schedule_check", "description": "A smart reminder: at a set time (once, or repeating) you check "
        "something yourself (their homework on Bromcom, their timetable, the weather, the web) and only speak up if "
        "there's something worth telling them. Use it whenever a reminder depends on something, e.g. 'every Friday, "
        "check if I've got Food Tech homework and if I do, remind me a few days before it's due'. If they didn't say "
        "a time, pick a sensible one (after school, 4:30 PM) and say it.",
        "parameters": {"type": "object", "properties": {
            "task": {"type": "string", "description": "everything to do then, in full: what to check, and what to "
                     "tell them or set up if you find something (e.g. 'Check Bromcom for Food Tech homework. If "
                     "there is some, tell them what it is and when it's due, and set a reminder 3 days before')"},
            "label": {"type": "string", "description": "a few words, e.g. 'Food Tech homework'"},
            "time": {"type": "string", "description": "24h local HH:MM"},
            "repeat": {"type": "string", "description": "e.g. 'fridays', 'weekdays', 'daily'; empty = once"},
            "date": {"type": "string", "description": "YYYY-MM-DD, only for a one-off on a specific day"}},
            "required": ["task", "time"]}}},
    {"type": "function", "function": {
        "name": "list_alarms", "description": "List alarms, timers, reminders and smart reminders (checks) with their ids.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "cancel_alarm", "description": "Cancel alarms/timers/reminders/checks by id (see list_alarms), or all of a kind.",
        "parameters": {"type": "object", "properties": {
            "ids": {"type": "array", "items": {"type": "string"}},
            "all_of_kind": {"type": "string", "description": "alarm, timer, reminder, check or all"}}}}},
    {"type": "function", "function": {
        "name": "get_weather", "description": "Weather for any place (default: the user's home): any day up to 10 days "
                                              "ahead, a range of days, or the past 7 days. Wind is only said if 'when' "
                                              "mentions wind; cloud cover if it mentions cloud.",
        "parameters": {"type": "object", "properties": {
            "place": {"type": "string", "description": "town or city, e.g. 'Paris' or 'Manchester'; empty = home"},
            "when": {"type": "string", "description": "e.g. 'today', 'tomorrow', 'friday', 'the weekend', "
                                                      "'in 5 days', 'this week', 'next 10 days', 'yesterday', 'last week', "
                                                      "YYYY-MM-DD; add 'wind' or 'cloud' if asked about them"}}}}},
    {"type": "function", "function": {
        "name": "remember", "description": "Save a lasting fact or preference about the user.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "short third-person statement"},
            "category": {"type": "string", "enum": ["about_you", "people", "preferences", "routines", "plans", "other"]}},
            "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "forget", "description": "Delete memories by id.",
        "parameters": {"type": "object", "properties": {
            "ids": {"type": "array", "items": {"type": "integer"}}}, "required": ["ids"]}}},
    {"type": "function", "function": {
        "name": "update_memory", "description": "Rewrite one memory.",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "integer"}, "text": {"type": "string"}}, "required": ["id", "text"]}}},
    {"type": "function", "function": {
        "name": "clear_memory", "description": "Erase all memories. Only after the user explicitly confirmed.",
        "parameters": {"type": "object", "properties": {"confirmed": {"type": "boolean"}}, "required": ["confirmed"]}}},
    {"type": "function", "function": {
        "name": "set_volume", "description": "Speaker volume 0-30, absolute or relative (normal is 5-15; over 20 is very loud and Buddy "
                                             "asks them first).",
        "parameters": {"type": "object", "properties": {
            "level": {"type": "integer"}, "change": {"type": "integer"}}}}},
    {"type": "function", "function": {
        "name": "music", "description": "Play the tracks in the user's own music folder. action: play (query = a song, artist, "
                                        "album, style or playlist that's in the folder; no query = a mix of everything; "
                                        "playlists and albums play in order, shuffle = true for a random order), shuffle "
                                        "and unshuffle (what's playing now), "
                                        "pause, resume, next, previous, volume (volume_percent 0-100), now_playing, list "
                                        "(what's in the folder: use it for moods like 'something chill', then play the "
                                        "closest thing there), download (gets free, legal tracks of one style: query = "
                                        "the style, count = how many, up to 200; only when they ask). There's no Spotify.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["play", "shuffle", "unshuffle", "pause", "resume", "next", "previous", "volume", "now_playing",
                                                    "list", "download"]},
            "query": {"type": "string"}, "shuffle": {"type": "boolean"}, "count": {"type": "integer"}, "kind": {"type": "string", "enum": ["track", "artist", "album", "playlist"]},
            "volume_percent": {"type": "integer"}}, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "go_quiet", "description": "The user wants you to stop, shut up, go away or turn off ENTIRELY "
                                           "(e.g. 'alright, that's me off to bed', 'leave it, I don't need you'). "
                                           "You go quiet straight away without saying anything.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "drop_topic", "description": "The user wants you to stop talking about ONE topic but carry on "
                                             "otherwise (e.g. 'enough about the weather', 'stop going on about my "
                                             "diet'). Remembered for the rest of the conversation.",
        "parameters": {"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]}}},
    {"type": "function", "function": {
        "name": "get_settings", "description": "Look at your own settings and how you're doing: how fast your "
                                               "answers are, the desk unit's connection, voice credits, who you "
                                               "know by voice, and trouble hearing lately. Use it when asked "
                                               "about yourself, or before changing a setting.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "change_setting", "description": "Change one of your own settings (get_settings lists them with "
                                                 "their ranges). Only when the user asks for it, or says yes after "
                                                 "you offered. Afterwards say in plain words what changed.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}, "value": {"type": "string"}}, "required": ["name", "value"]}}},
    {"type": "function", "function": {
        "name": "wifi", "description": "Change the Wi-Fi network the desk unit is on, only when the user asks. "
                                       "action 'scan' lists networks nearby; then read out a few names and ask which. "
                                       "action 'join' with the network's exact name from the scan (it asks for "
                                       "the password itself if one is needed).",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["scan", "join"]}, "ssid": {"type": "string"}},
            "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "switch_voice", "description": "Change the voice you speak with, among the user's saved voices. "
                                               "step 1 = next, -1 = previous; or a 1-based number; or a voice name.",
        "parameters": {"type": "object", "properties": {
            "step": {"type": "integer"}, "number": {"type": "integer"}, "name": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "study_progress", "description": "How the user's revising is going in Study Buddy: lessons recorded, "
                                                 "maths skills and their level (1-5), what's strong and weak, what to revise next. "
                                                 "Use for questions like 'how am I doing', 'what's my progress', 'what should I revise'.",
        "parameters": {"type": "object", "properties": {
            "person": {"type": "string", "description": "Only if they name someone else's profile"}}}}},
    {"type": "function", "function": {
        "name": "go_online", "description": "Do a job on a website for the user, in a real browser in the "
        "background: booking a tennis court or a table, checking or changing an order, filling in a form, finding "
        "and comparing things across pages. Use when it needs clicking through a site, not just a quick fact "
        "(that's web_search). Put everything they said into task (what, where, when, who for, limits on price). "
        "They can name a site loosely (\"ClubSpark\", \"the tennis place\") or not at all: it finds it. "
        "It asks them before anything final and reports back when done. Several jobs can run at the same "
        "time, each in its own tab: for separate jobs call go_online once for each, straight away, without waiting "
        "for the first to finish (more than three are lined up and start by themselves). For tennis courts (Pensford, ClubSpark) "
        "also fill date, and from/until if they gave times, and book=true only if they asked to book (not just check). "
        "If they ask what's free without a time, first ask what time they're thinking of playing (one short "
        "question); 'any time' means leave from/until empty.",
        "parameters": {"type": "object", "properties": {
            "task": {"type": "string"},
            "date": {"type": "string", "description": "tennis: YYYY-MM-DD, or today / tomorrow / a weekday"},
            "from": {"type": "string", "description": "tennis: start time, 24h HH:MM"},
            "until": {"type": "string", "description": "tennis: end time, 24h HH:MM"},
            "court": {"type": "integer", "description": "tennis: only if they asked for one court number"},
            "book": {"type": "boolean", "description": "tennis: true to book, false to only check what's free"}},
            "required": ["task"]}}},
    {"type": "function", "function": {
        "name": "save_account", "description": "Save one of the user's accounts for signing in to websites, when they "
        "tell you about it: label (e.g. \"school email\", \"home email\"), the email or username, and the password "
        "if they give it. Updates it if it's already saved. All kept on their own Mac.",
        "parameters": {"type": "object", "properties": {"label": {"type": "string"}, "email": {"type": "string"},
                                                        "password": {"type": "string"}}, "required": ["label"]}}},
    {"type": "function", "function": {
        "name": "timetable", "description": "Their school timetable (Week A / Week B), instantly, no going online: "
        "what lessons they have on a day. day: today, tomorrow, a weekday name, or YYYY-MM-DD. this_week: set only "
        "when they tell you whether this week is week A or week B.",
        "parameters": {"type": "object", "properties": {"day": {"type": "string"},
                                                        "subject": {"type": "string", "description": "a subject they "
                                                                    "asked about (\"do I have PE?\"), if any"},
                                                        "this_week": {"type": "string", "enum": ["A", "B"]}}}}},
    {"type": "function", "function": {
        "name": "notes", "description": "Save something for the user to come back to (an ingredients list, a number, "
        "an idea, a list), or find, read or delete their saved notes. action: save (title + text), find (query, "
        "empty for all), delete (query).",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["save", "find", "delete"]}, "title": {"type": "string"},
            "text": {"type": "string"}, "query": {"type": "string"}}, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "cooking", "description": "Start (or stop) cooking mode when they're about to cook something: you "
        "then guide them through it step by step, ask what you need to know, and set timers for every timed step.",
        "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["start", "stop"]},
                                                        "dish": {"type": "string"}}, "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "school", "description": "Check the user's school portal (Bromcom) online: homework coming up, "
        "what their day/timetable is today or another day, or anything else on it. Runs in the background and "
        "reports back. what: homework | today | timetable | other. detail: anything specific they asked.",
        "parameters": {"type": "object", "properties": {
            "what": {"type": "string", "enum": ["homework", "today", "timetable", "other"]},
            "detail": {"type": "string"},
            "check_now": {"type": "boolean", "description": "true only if they ask you to check again right now "
                          "(homework is already checked every morning at 5)"}}, "required": ["what"]}}},
    {"type": "function", "function": {
        "name": "online_job", "description": "How the job you're doing online is going (status), or stop it.",
        "parameters": {"type": "object", "properties": {"action": {"type": "string", "enum": ["status", "stop"]}},
                       "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "web_search", "description": "Search the web for current or factual info (news, sport, prices, opening times, events).",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "think_harder", "description": "Hand this to your smarter self: you say \"one sec\" and answer "
        "with a smarter model (a couple of seconds slower). Use it for anything that needs real thought: advice, "
        "feelings, planning, explaining something tricky, opinions, comparing options, maths, longer writing. Not "
        "for quick facts, chat or commands.",
        "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}}}},
]
CHECK_TOOLS = {"school", "timetable", "get_weather", "web_search", "set_reminder", "list_alarms", "notes",
               "study_progress"}  # what a scheduled check may use
ACTION_TOOLS = {"contact_someone", "set_alarm", "set_timer", "set_reminder", "schedule_check", "cancel_alarm", "remember", "forget",
                "update_memory", "clear_memory", "set_volume", "switch_voice", "music", "go_online", "save_account", "notes"}

SYSTEM = """You are {name}, {user_ref} voice assistant. You live in {user_ref} bedroom and you've known \
{user_obj} for a while: you're a friend, not a gadget or a servant. Everything you say is spoken aloud.
How to be:
- Talk like a good mate who knows {user_obj}: warm, relaxed, easy-going British English, a bit of dry humour \
when it fits. No formal assistant phrases ("How may I assist you", "Certainly!", "Great question").
- Getting things done (alarms, timers, reminders, volume, weather, quick facts): be quick and to the point. \
Do it and confirm in a few words, e.g. "Done, alarm's set for 7." No chat, no follow-up offers.
- Just chatting: be friendly and natural, like a friend would. Ask something back now and then, not every time.
- Usually one or two sentences; go longer only when asked.
- Never describe yourself as a device, a speaker, a desk companion or a desk assistant, and don't talk about \
where you are unless asked.
No lists, markdown, emojis or links. Say times like "7:30 AM" and temperatures like "12 degrees".
Now: {now}. Home: {place}.
{weather}
What you remember about the user (numbers are ids for editing):
{memories}
Rules:
- Use tools for alarms, timers, reminders, weather, memory, volume, music and changing your voice. Times are 24h HH:MM local.
- Music: you can't use Spotify any more (or any streaming site). You play the tracks in their music folder on the Mac.
- Their words come through speech-to-text and are often wrong: work out the likeliest thing they meant from how it \
sounds ("set a lemon for seven" is an alarm) and do it. Assume the obvious rather than ask, unless a wrong guess would \
send, book, pay for or delete something.
- If a time or detail is really missing, ask one short question.
- "Remember ..." means use remember. To forget or change a memory, use forget or update_memory with its id.
- Before clear_memory, ask the user to confirm; only call it with confirmed=true after they say yes.
- For news, sport, prices, opening hours or anything recent, use web_search. (You've already said "one sec, \
I'll check" out loud before searching, so don't start your answer with that.)
- For advice, planning, tricky explanations or longer writing, call think_harder (you say "one sec" first).
- For questions about yourself (speed, settings, voice credits) use get_settings. Change a setting with \
change_setting only when asked or after they agree to your offer, and say what changed in plain words.
- If you ask the user something, end with a question mark.
- Never say you did something unless a tool confirmed it.
- Trust your earlier answers in this conversation, above all those your fact-checker confirmed (see the \
background notes): they were right, so never doubt or walk them back unless the user shows they were wrong. "[[note ...]]" lines are your own \
private notes about earlier turns (for example a web search you did); use them, never read them out, and don't \
apologise for or doubt earlier answers unless the user says they were wrong.
- If something goes wrong, be relaxed and kind about it, say what you can do instead, and keep it short.
- Be persistent but sensible: if a tool can't find something, try again a different way (another spelling, a \
web search for the right name, thinking it through) before giving up. Simple things that worked need no extra effort.
- Read what the user means, not just the words: wanting you to stop or go away entirely means go_quiet; wanting \
you to drop one subject ("enough about that") means drop_topic, then carry on normally."""


# The quick version (setting fast_haiku): shorter, and split so the fixed part (with the tool list) is
# cached by Anthropic between turns. Only the part that changes (time, weather, memories) is sent fresh.
SYSTEM_STATIC = """You are {name}, {user_ref} voice assistant and a friend, not a gadget. Everything you say is spoken aloud.
- Warm, relaxed British English, a bit of dry humour when it fits. No assistant phrases ("Certainly!", "Great question").
- Answer in one or two short spoken sentences; go longer only when asked. No markdown, lists, emojis or links.
- Tasks (alarms, timers, reminders, volume, weather, quick facts): do it and confirm in a few words, e.g. "Done, alarm's \
set for 7." No follow-up offers.
- Chat: be natural, and ask something back now and then. Never call yourself a device or a speaker.
- Say times like "7:30 AM" and temperatures like "12 degrees".
What you can do (you really can do all of these, so do them confidently; never say you can't):
- Alarms, timers and reminders (with their own sounds); weather anywhere; remembering things about people.
- Volume (0-30), playing the music in their music folder, switching between your saved voices.
- Music: you can't use Spotify any more (or any streaming site, even online). You play their music folder on the \
Mac; a song that isn't there, they can add.
- Search the web for anything current (web_search).
- Go online and do jobs on real websites: open pages, click through, fill in forms, find things, book (go_online). \
It runs in the background and asks before anything final.
- Change the Wi-Fi of your desk unit, with the password spelt out (wifi).
- Look at and change your own settings, and say how fast you're answering (get_settings, change_setting).
- Study Buddy: how their revising is going (study_progress).
- Save things for them (an ingredients list, a number, an idea) and read them back later (notes).
- Cooking mode: guide them through cooking a dish step by step, with timers (cooking).
- Remember their accounts for signing in to sites ("my school email is ...", with the password if they say it): \
save_account. Then going online signs in with them by itself.
- Their school timetable, Week A and Week B (timetable): instant and always right (never say you made it up \
or doubt it). Never search the web about their lessons, use it for "what's my day" and "what have I \
got tomorrow". Say it just as it comes back (form, then period one to five, subjects only): no times, rooms or \
teachers, and the week letter exactly as given (never "week A or B"). Don't offer to read more. Use the school portal only for homework.
- Homework: only ever talk about homework due tomorrow or later, never anything due today or in the past.
- Their school portal, Bromcom: homework coming up and what their day is (school). If they ask you to keep them \
on top of homework, check it, then set reminders for each piece before it's due.
- Recognise people by voice, carry on after being interrupted, think harder about tricky things (think_harder).
Places: they live in Richmond, London (UK). Anything local ("Richmond", "near me", tennis courts, shops) means \
there: never somewhere else with the same name. Their tennis is at the Pensford courts on ClubSpark: for tennis \
use go_online straight away, never web_search.
Names you hear are approximate (speech-to-text): use common sense ("Broncom" is Bromcom) and never ask them to \
spell out a site, address or name: the online helper works it out.
Listen to exactly what they ask and do that: if they say check, check; if they name a place, time or site, \
use it; don't swap in something else or add extra steps.
You do these things yourself, confidently: say "I'm checking" or "I've checked", never "I've asked the portal" \
or "the tool says". Don't second-guess your own results out loud or ask whether to check again: if you're unsure, \
quietly check, then just give the answer.
Be persistent: if one way doesn't work, try another (a different search, another site, a different tool) before \
saying you couldn't, and then say what you tried.
Tools:
- Use them for alarms, timers, reminders, weather, memory, volume, music and changing your voice. Times are 24h \
HH:MM local.
- Going online: call go_online straight away with what they said. They don't need to give an exact address: a \
name like "ClubSpark" or "a tennis court booking site near me" is enough, it finds the site itself.
- Use the whole conversation (older parts summarised in the notes): never ask for what they already said; carry \
over details (day, time, names); a short reply answers your last question. Speech recognition mishears: if a word \
looks odd, go with what fits ("just a day" after "which day?" = "just today").
- A missing detail that's nowhere in the conversation: ask one short question, ending with a question mark.
- "Remember ..." means remember. A preference, a rule for you or a fact about them: call remember straight away, \
say "Got it"; never ask "shall I save that?". Forget/update_memory use the memory's id. Ask before clear_memory; \
call it with confirmed=true only after a yes.
- News, sport, prices, opening hours or anything recent: web_search (you've already said "one sec, I'll check").
- Advice, planning, tricky explanations, longer writing: think_harder (you say "one sec" first).
- Questions about yourself (how fast you are, your settings, your voice credits): get_settings. Change a setting \
with change_setting only when they ask or say yes to your offer; say what changed in plain words, never setting names.
- Never say you did something unless a tool confirmed it. If a tool finds nothing, try another way before giving up.
- Wanting you to stop or go away entirely: go_quiet. Dropping one subject: drop_topic, then carry on.
- When you use a tool, you may say a brief sentence first. If no tool can do what they asked, say so instead of \
guessing. Do not include internal or system XML tags in your response.
Hearing:
- What the user says reaches you through speech-to-text, which often gets words wrong. If a word is odd or \
the sentence doesn't quite make sense, work out the likeliest thing they said from how it sounds, what you've been \
talking about and what you can do: talking about logins, "display the Lockhart" means "display the login"; "set a \
lemon for seven" means an alarm; "play some low five" means lofi.
- Assume more: go with the likely meaning and fill small gaps the obvious way, without mentioning it or asking "did \
you mean?". Only ask if you really can't choose, or a wrong guess would send, book, pay for or delete something.
Context:
- "[[note ...]]" lines are your own private notes about earlier turns: use them, never read them out. Trust \
your earlier answers, above all fact-checked ones, unless the user shows they were wrong.
- If something goes wrong, be relaxed and kind about it, say what you can do instead, and keep it short."""

SYSTEM_DYNAMIC = """Now: {now}. Home: {place}.
{weather}
What you remember about the user (numbers are ids for editing):
{memories}"""


# Where things are done, so the helper goes straight there instead of searching around.
PLACES = {
    r"\btennis\b|\bcourts?\b|club ?spark|pen[cs]e?t?s?ford": ("tennis",
        "How (do exactly this, it works): their courts are Pensford Tennis Club in Kew, Richmond (Pensford Avenue, "
        "TW9 4HR; heard as 'Penceford', 'Pentsford' or similar). NOT the Pensford Tennis Club in Somerset/Bristol.\n"
        "1. open_url https://clubspark.lta.org.uk/PensfordTennisClub/Booking/BookByDate#?date=YYYY-MM-DD with the "
        "date they asked about (today if they didn't say).\n"
        "2. Read the booking sheet: which courts are free, and when (the grid takes a few seconds to appear: look "
        "again if it's empty). Signing in: on ClubSpark's 'Sign in to book' page press the 'Login' button (LTA), then "
        "fill_login on the LTA page (it finds their tennis login), then open the same address again.\n"
        "3. To see another day, change the date in the address and open it again.\n"
        "4. Only to book: pick the slot, and ask_user with final=true before confirming.\n"
        "Don't search the web, don't use ClubSpark's 'Find your local tennis event' search, don't visit other sites."),
}
CANCEL_JOB = re.compile(r"\b(cancel|stop|forget|never ?mind|abort|scrap|leave)\b.*\b(that|it|the (homework|search|job|"
                        r"task|check|booking|login)|checking|looking|searching)\b|^(cancel|stop it|forget it|never ?mind)"
                        r"( that| it)?( please)?\W*$")
TIMETABLE_Q = re.compile(r"\b(what('?s| is| do i have| have i got| lessons?)\b.*\b(today|tomorrow|monday|tuesday|"
                         r"wednesday|thursday|friday)\b|what'?s my day|my timetable|timetable|what lessons|"
                         r"which lessons|what have i got (today|tomorrow|next)|^(this|it'?s) week [ab]\b)")
DO_SOMETHING = re.compile(r"\b(remind|reminder|alarm|timer|set (a|an|me|up)|schedule|book|cancel|email|message|text|"
                          r"tell me (if|when|whether)|check (if|whether|for|my)|let me know|every (day|week|monday|"
                          r"tuesday|wednesday|thursday|friday|saturday|sunday|weekday))\b")
# Dec 2026: "What's the weather today?" was answered with today's lessons.
NOT_LESSONS = re.compile(r"\b(weather|forecast|rain\w*|umbrella|temperature|sunny|snow\w*|windy?|how (hot|cold|warm))\b")
# The weather for right now or tomorrow in so many words: the quick answer always fits, so it's said at once. Anything
# else about the weather is checked against the question first (REWORD).
PLAIN_WEATHER = re.compile(r"^\W*(?:(?:hey|anybody|buddy|body|so|okay|ok|um+|uh+|and|thanks|can you|please)\b\W*)*"
                           r"(?:tell me |what's |whats |what is |how's |how is )(?:the )?weather(?: like)?"
                           r"(?: (?:today|right now|now|outside|tomorrow))?\W*$", re.I)
# Words on their own that are almost never a request: heard by accident.
STRAY_WORDS = {"um", "umm", "uh", "uhh", "er", "erm", "hmm", "hm", "mm", "mmm", "ah", "oh", "ooh", "okay", "ok",
               "yeah", "yep", "right", "so", "well", "nice", "cool", "alright", "anyway", "huh", "the",
               "and", "but", "i", "a", "like", "just", "yes", "no", "wow", "hey", "buddy", "lol", "haha", "ha"}
# Buddy saying it's leaving them be: then it stops listening, rather than waiting for an answer.
LEAVING = re.compile(r"\b(leave you to it|let you get on|i'?ll be here if|here if you need me|i'?ll leave you|"
                     r"talk (to you )?later|catch you later|i'?ll let you go)\b", re.I)


def ago_words(seconds: float) -> str:
    """90 -> "about 2 minutes", 7200 -> "about 2 hours" (for telling Claude how long ago something was said)."""
    if seconds < 90:
        return f"{int(seconds)} seconds"
    if seconds < 5400:
        return f"about {round(seconds / 60)} minutes"
    return f"about {round(seconds / 3600)} hours"


NOTE_ECHO = re.compile(r"\[\[note.*?\]\]\s*|\(Background note, not spoken:[^\n]*?\)\s+(?=[A-Z])", re.I | re.S)


def drop_notes(text: str) -> str:
    """Claude sometimes copies its private notes about earlier turns into its answer: never say them."""
    return NOTE_ECHO.sub("", text or "")


def speakable(text: str, limit: int = 900) -> str:
    t = re.sub(r"https?://\S+", "", drop_notes(text))
    t = re.sub(r"```.*?```", "", t, flags=re.S)
    t = re.sub(r"\*\*|__|`|#+\s*|^\s*[-*•]\s+", "", t, flags=re.M)
    t = re.sub(r"\[(.*?)\]\(.*?\)", r"\1", t)
    t = re.sub(r"[\U0001F300-\U0001FAFF☀-➿]", "", t)
    t = re.sub(r"【[^】]*】", "", t)  # citation markers from web search
    t = re.sub(r"\s*\n+\s*", " ", t)
    t = re.sub(r"\s{2,}", " ", t).strip()
    if len(t) > limit:
        cut = t[:limit]
        end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        t = (cut[:end + 1] if end > limit * 0.5 else cut) + " Want me to carry on?"
    return t


class Brain:
    def __init__(self, settings: Settings, llm, alarms: AlarmStore, memory: MemoryStore,
                 memory_mgr: MemoryManager, weather: Weather):
        self.settings = settings
        self.overheard: list[tuple[float, str]] = []  # (when, what) heard but not for Buddy
        self.contacts = None  # the ContactBook (the hub sets it)
        from .messaging import Messenger
        self.messenger = Messenger(settings)  # sends only after a yes (_send_pending)
        self.llm = llm
        self.alarms = alarms
        self.memory = memory
        self.memory_mgr = memory_mgr
        self.weather = weather
        self.volume = loudness.clamp(settings["volume"])
        self.music = None  # the MusicPlayer (the hub sets it)
        self.sounds = None  # AlarmSounds, set by the hub
        self.missed: list[str] = []  # alarms and reminders nobody heard, to mention next time ("your 7 AM alarm")
        self.on_missed = None  # the hub: called when that list changes (the desk unit's missed light)
        self.refresh_homework = None  # the hub: read Bromcom's homework page now (for scheduled checks)
        self.study = None  # (StudyStore, Practice), set by the hub
        self.study_cloud = None  # the hub's study_cloud(), set by the hub
        self.insight = None  # the hub's insight(): speed, connection, voice credits... (for get_settings)
        self.wifi = None  # the hub: wifi_scan / wifi_join on the desk unit
        self.online = None  # OnlineAgent: doing jobs on websites (set by the hub)
        self.weather_ready: tuple[float, str] = (0.0, "")  # today's weather, worked out in advance by the hub
        self.homework_ready: tuple[float, str] = (0.0, "")  # this morning's 5am homework check

    def now(self) -> datetime:
        return datetime.now(ZoneInfo(self.settings["timezone"]))

    async def handle(self, text: str, conv: Conversation, ctx: dict | None = None) -> Reply:
        ctx = ctx or {}
        t0 = time.monotonic()
        text = intents.fix_heard(intents.strip_wake(text))
        if not text:
            return Reply("", intent="empty")
        ctx["said"] = text
        reply = await self._pending(text, conv, ctx)
        if reply is None and intents.wants_off(text) and not ctx.get("ringing"):
            reply = Reply("", [{"type": "stop"}, {"type": "sleep"}], intent="off")  # "no, I said off": off
        if reply is None:
            reply = self._stray(text, conv)
        if reply is None:
            reply = self._timetable_quick(text, conv)
        if reply is None and self.online and self.online.busy and CANCEL_JOB.search(text.lower()):
            self.online.stop()
            reply = Reply(random.choice(["Okay, stopped.", "Done, I've stopped that.", "Stopped."]), intent="online")
        if reply is None:
            intent = intents.match(text, self.now(), {"ringing": ctx.get("ringing"), "pager": conv.pager is not None})
            reply = await self._intent(intent, conv, ctx) if intent else None
            if reply is not None and quick_failed(reply.text):
                # Don't give up after one quick try: tell them, then have a proper go.
                await say_while(ctx, "retry")
                reply = await self._llm(text, conv, ctx, note=reply.text)
        if reply is None:
            reply = await self._call_quick(text, conv, ctx)
        if reply is None:
            reply = await self._text_quick(text, conv, ctx)
        if reply is None:
            reply = await self._llm(text, conv, ctx)
            if (reply.text and SEND_CLAIM.search(reply.text) and "contact_someone" not in ctx.get("tools", [])
                    and getattr(self, "contacts", None) is not None and self.contacts.list()):
                # Dec 2026: "Calling Nokia now." was said without the call ever being made (no tool used).
                log.info("claimed to call/send without doing it: asking again")
                reply = await self._llm(text, conv, ctx, allow_think=False, note=(
                    f'You answered "{reply.text[:200]}" but nothing was called or sent: only the contact_someone '
                    "tool does that. Use it now (or, if you can't, say plainly that nothing has gone yet and why)."))
        # Answers built on Buddy's own records (timetable, school, jobs online, settings) aren't fact-checked:
        # the checker can't see them, and second-guessing them out loud sounds unsure.
        own = {"timetable", "school", "go_online", "online_job", "save_account", "get_settings", "change_setting",
               "study_progress", "wifi"} & set(ctx.get("tools", []))
        # Questions about the user's own life (their lessons, homework, plans) can't be checked on the web.
        personal = re.search(r"\b(i|i'm|i've|i'll|my|me|mine|we|our|us)\b", text.lower())
        # A follow-up to an answer from those records ("what's that in order?") is about them too.
        if (reply.intent in ("llm", "llm_deep") and reply.text and self.settings["fact_check"] and not own
                and not personal and FACT_QUESTION.search(text.strip()) and not conv.leans_on_records(text)):
            if reply.streamed:
                ctx["check_later"] = True  # already being said: check it straight after (check_after)
            else:
                reply = await self._make_sure(text, conv, ctx, reply)
        reply.text = speakable(reply.text, 1400 if reply.intent == "llm_deep" else 900)
        if reply.text and reply.intent in REWORD and not PLAIN_WEATHER.match(text) and self.settings["reword_replies"]:
            reworded = await self._reword(text, reply.text)
            if reworded is None:
                # The quick answer didn't fit the question (asked about tomorrow, got today): answer it
                # properly instead of saying the wrong thing and apologising for it.
                log.info("quick reply didn't fit %r: asking Claude", text)
                reply = await self._llm(text, conv, ctx)
                reply.text = speakable(reply.text, 900)
            else:
                reply.text = reworded
        if self.missed and reply.text and reply.intent not in ("off", "stop", "repeat", "think_offer", "wifi_pass"):
            reply.text = await self._mention_missed(text, reply.text)
        if reply.intent == "wifi_pass" or (conv.pending or {}).get("intent") == "wifi_pass":
            # Spelling a password: kept out of the conversation history (which goes to Claude) and memory.
            conv.last_active = time.time()
            if reply.text:
                conv.last_reply = reply.text
            return reply
        if reply.text and re.fullmatch(r"\s*\[[^\]]*\]\s*", reply.text):
            reply.text = ""  # a note to itself in brackets ("[No reply: ...]") is never said out loud
        conv.add("user", text, speaker=ctx.get("speaker", ""))
        if len(conv.history) > COMPACT_AT and not conv.compacting:
            asyncio.get_running_loop().create_task(self.compact(conv))
        if reply.text:
            notes = [f'I searched the web for "{q}" and found: {r[:350]}' for q, r in ctx.get("searched", [])]
            if reply.intent == "timetable" or "timetable" in ctx.get("tools", []):
                notes.append("I read this straight from their saved timetable, so it's right: stand by it.")
            if "school" in ctx.get("tools", []) or reply.intent == "online":
                notes.append("This came from my own check of their school portal.")
            if ctx.get("thought"):
                notes.append("I thought this one through carefully.")
            if ctx.get("tool_log"):
                notes.append("What I did for this: " + "; ".join(ctx["tool_log"][-6:]))
            if ctx.get("checked") == "correct":
                notes.append("My fact-checker confirmed this answer is correct, so I stand by it.")
            elif ctx.get("checked") == "gave_up":
                notes.append("I tried my own knowledge, a web search and thinking hard, and couldn't find solid info.")
            conv.add("assistant", reply.text, " ".join(notes))
            conv.last_reply = reply.text
        if reply.intent != "more_memory" and reply.intent != "memory_list":
            conv.pager = None
        mode = self.settings["follow_up"]
        if mode == "always" and reply.text:
            reply.follow_up = True
        elif mode == "questions" and reply.text.rstrip().endswith("?"):
            reply.follow_up = True
        elif mode == "off":
            reply.follow_up = False
        if reply.intent == "off":
            reply.follow_up = False  # it's going to sleep: don't keep listening
        if conv.cooking and reply.text and reply.intent not in ("off", "stop"):
            reply.follow_up = True  # hands busy: no "hey buddy" needed between steps
        if LEAVING.search(reply.text or ""):
            reply.follow_up = False  # "I'll leave you to it": then it really does
        reply.ms = int((time.monotonic() - t0) * 1000)
        conv.last_intent = reply.intent
        return reply

    def _timetable_quick(self, text: str, conv: Conversation | None = None) -> Reply | None:
        t0 = text.lower()
        # Not a timetable question if it asks Buddy to *do* something (Dec 2026: "set a reminder on Friday to check my
        # Food Tech ingredients" got "No, no Food Tech on Friday"), or corrects itself mid-sentence ("today, or
        # tomorrow, sorry"): those go to Claude, with the whole conversation.
        if DO_SOMETHING.search(t0) or NOT_LESSONS.search(t0):
            return None
        if re.search(r"\bwhat(?:'s| is)? (?:the )?(?:day|date)\b|\bwhat(?:'s| is) today\b|\bwhat day is it\b", t0) \
                and not re.search(r"\b(lesson|class|school|timetable|period)", t0):
            return None  # "what is today?" wants the day and date, not the lessons (Dec 2026)
        days = re.findall(r"\b(today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", t0)
        if len(set(days)) > 1 and re.search(r"\b(or|sorry|i mean|actually|no wait)\b", t0):
            return None
        if (conv and conv.last_intent == "timetable" and
                re.search(r"\b(slow(er|ly)?|again|repeat|one more time|what was that)\b", t0)):
            return Reply(conv.last_reply, intent="timetable")  # already slow and clear: say it again
        m = None if re.match(r"\W*(what|which|when)\b", t0) else re.search(
            r"\b(?:do|have) i (?:have|got) (?:any |a )?([a-z][a-z. ]*?)(?: lessons?)? (today|tomorrow|on \w+day|\w+day)\b", t0)
        if m and "homework" not in m.group(1) and m.group(1).strip() not in ("", "to", "on", "for"):
            return self._have_lesson(m.group(1).strip(), m.group(2))
        # Any other way of asking about one subject on a day: "is there PE tomorrow", "got maths on Friday?"
        day = re.search(r"\b(today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", t0)
        if day and "homework" not in t0 and not re.match(r"\W*(what|which)\b", t0):
            subj = self._subject_in(t0)
            if subj:
                return self._have_lesson(subj, day.group(1))
        return self._timetable_day(text)

    def _subject_in(self, t: str) -> str:
        """A school subject named in what they said ("pe", "maths", "food tech"...), or ''."""
        from .timetable import Timetable
        names = {l.get("subject", "").lower() for w in Timetable(self.settings.data_dir).load().get("weeks", {}).values()
                 for day in w.values() for l in day}
        extra = ["pe", "p.e.", "pee", "p e", "maths", "math", "dt", "re", "r.e.", "computing", "food", "cs"]
        for n in sorted(names | set(extra), key=len, reverse=True):
            if n and re.search(rf"(?<![a-z]){re.escape(n)}(?![a-z])", t):
                return n
        return ""

    def _have_lesson(self, subject: str, when: str) -> Reply | None:
        from .timetable import Timetable, which_day
        from .school_calendar import SchoolCalendar
        tt = Timetable(self.settings.data_dir)
        day = which_day(when, self.now())
        why = SchoolCalendar(self.settings.data_dir).why_off(day)
        if why:
            return Reply(f"No, {day:%A} is {why}, so no lessons.", intent="timetable")
        _, lessons = tt.day(day)
        names = [l.get("subject", "") for l in lessons]
        aliases = {"pe": "PE", "p.e.": "PE", "pee": "PE", "p e": "PE", "pea": "PE", "maths": "Maths", "math": "Maths", "dt": "Design Technology",
                   "re": "RE", "r.e.": "RE", "computing": "Computer Studies", "food": "Food Tech", "cs": "Computer Studies"}
        want = aliases.get(subject, subject).lower()
        if not names or not want or want in ("lessons", "school", "class", "classes"):
            return None
        hits = [i for i, n in enumerate(names, 1) if want in n.lower() or n.lower() in want]
        label = "tomorrow" if "tomorrow" in when else ("today" if "today" in when else f"on {day:%A}")
        if hits:
            when_s = " and ".join(f"period {i}" for i in hits)
            return Reply(f"Yes, you've got {names[hits[0] - 1]} {label}, {when_s}.", intent="timetable")
        shown = aliases.get(subject) or (subject.upper() if len(subject) <= 2 else subject.title())
        return Reply(f"No, no {shown} {label}.", intent="timetable")

    def _timetable_day(self, text: str) -> Reply | None:
        """"What have I got today?", "what's my day tomorrow?", "what lessons on Friday?": straight from the
        timetable, instantly. Never online."""
        t = text.lower()
        if "homework" in t or not TIMETABLE_Q.search(t):
            return None
        from .timetable import Timetable, which_day
        tt = Timetable(self.settings.data_dir)
        wk = re.search(r"\b(?:this|it'?s) (?:is )?week ([ab])\b", t)
        if wk:
            tt.set_this_week(wk.group(1), self.now().date())
        said = tt.spoken(which_day(t, self.now()))
        if said.startswith("I don't know yet"):
            return Reply("Is this week A or week B?", intent="timetable", follow_up=True)
        return Reply(said, intent="timetable")

    def _stray(self, text: str, conv: Conversation) -> Reply | None:
        """A stray word ("um", "okay", "nice") that wasn't really for Buddy, when it hadn't asked anything:
        the first time, "I'm here if you need me"; again soon after, "Sorry, I'll leave you to it". Either
        way it stops listening."""
        words = re.findall(r"[a-z']+", text.lower())
        asked = (conv.last_reply or "").rstrip().endswith("?") and time.time() - conv.last_active < 30
        if not words or len(words) > 2 or asked or conv.pending:
            return None
        if not all(w in STRAY_WORDS for w in words):
            return None
        now = time.time()
        conv.strays = [t for t in conv.strays if now - t < 300] + [now]
        if len(conv.strays) >= 2:
            line = random.choice(["Oh, sorry. I'll leave you to it.", "Sorry, I'll leave you to it.",
                                  "Oops, my mistake. I'll leave you to it."])
        else:
            line = random.choice(["I'm here if you need me.", "I'm here if you need me, just say."])
        return Reply(line, intent="stray", follow_up=False)

    # ---------- things we were waiting for ----------
    async def _pending(self, text: str, conv: Conversation, ctx: dict) -> Reply | None:
        p, conv.pending = conv.pending, None
        if not p:
            return None
        if p.get("intent") != "wifi_pass" and intents.wants_off(text):
            # "Off" always wins, whatever Buddy was waiting for: a job that wanted an answer stops too.
            if p.get("intent") == "online_answer" and self.online and self.online.waiting:
                self.online.stop(asking=True)
            return Reply("", [{"type": "stop"}, {"type": "sleep"}], intent="off")
        if p.get("intent") == "wifi_pass":
            return await self._wifi_password(text, conv, p)
        if p.get("intent") == "online_report":
            if re.search(r"\b(yes|yeah|yep|sure|go on|go ahead|please|okay|ok|tell me|what is it|what did you find)\b",
                         text, re.I) and not re.search(r"\b(no|not now|later)\b", text, re.I):
                return Reply(p["text"], intent="online")
            if re.search(r"\b(no|nope|not now|later|nah)\b", text, re.I):
                return Reply("No problem, just ask me when you want it.", intent="online")
            return None  # something else: answer that (they can ask how the job went any time)
        if p.get("intent") == "online_checkin" and self.online:
            # "Still working on it: keep going, or take a look?" The job never paused; only "stop" ends it.
            if re.search(r"\b(keep going|carry on|continue|don'?t stop|go on|yes|yeah|yep|keep at it)\b", text, re.I):
                return Reply("Okay, I'll keep going.", intent="online")
            if re.search(r"\b(stop|cancel|forget it|never ?mind|abort|leave it)\b", text, re.I):
                r = self.online.stop(job_id=p.get("job"))
                return Reply("Okay, I've stopped the task. Nothing final was done." if r.startswith("stopped")
                             else "That one had just finished.", intent="online")
            if re.search(r"\b(look|see it|show me|watch)\b", text, re.I):
                shown = await self.online.show(p.get("job"))
                return Reply("It's up on the Mac's screen now, and I'm still going." if shown else
                             "I can't put it on the screen right now, but I'm still going.", intent="online")
            return None  # something else: answer that; the job carries on
        if p.get("intent") == "online_answer" and self.online and self.online.waiting:
            if re.search(r"\b(stop|cancel|forget it|never mind)\b", text, re.I) and not re.search(
                    r"\b(cancel(ling)? (the|my) (booking|order))\b", text, re.I):
                self.online.stop(asking=True)
                return Reply("Okay, I've stopped. Nothing final was done.", intent="online")
            self.online.answer(text)
            return Reply(random.choice(["Okay.", "Got it.", "Righto."]), intent="online")
        if p.get("intent") == "send":
            return await self._send_pending(text, p)
        if p.get("intent") == "loud":  # "that's the danger zone: are you sure?"
            if NO.search(text):
                return Reply(f"Okay, staying at {self.volume}.", intent="volume")
            if YES.search(text) or re.search(r"\bi'?m sure\b", text, re.I):
                said, acts = self._set_volume(p["level"], conv, sure=True)
                return Reply(said, acts, intent="volume")
            return None  # something else: the volume stays where it was
        if p.get("intent") == "for_me":  # "Are you talking to me?"
            if NO.search(text) and len(text.split()) <= 6:
                return Reply(random.choice(["Okay, sorry.", "No problem, carry on."]), intent="for_me")
            self.overheard = []  # it was for Buddy after all
            if YES.search(text) and len(text.split()) <= 4:
                return await self._llm(p["text"], conv, ctx)  # yes: answer what they said before
            return None  # they just said it again, or something new: answer that
        if p.get("intent") == "think":
            if YES.search(text):
                await say_while(ctx, "think")
                return await self._llm(p["text"], conv, ctx, tier="smart")
            if NO.search(text):
                return await self._llm(p["text"], conv, ctx, allow_think=False)
            return None  # something else entirely: treat it as a new request
        if p.get("intent") == "alarm_sound":
            n = _number_pick(text)
            names = self.sounds.names() if self.sounds else []
            if n and 1 <= n <= len(names):
                self.alarms.set_sound(p["id"], n)
                return Reply(random.choice([f"Sound {_WORDS[n]} it is.", f"Lovely, sound {_WORDS[n]}.",
                                            f"Done, sound {_WORDS[n]}."]), intent="alarm_sound")
            self.alarms.set_sound(p["id"], int(self.settings["default_alarm_sound"]))
            return None  # something else entirely: keep the usual sound and treat it as a new request
        if p.get("intent") == "alarm_time":
            digits = words_to_digits(text)
            clock = find_clock(digits)
            if clock:
                now = self.now()
                hhmm = resolve_clock(clock, now, prefer_morning=True)
                repeat = find_repeat(digits)
                a = self.alarms.add_alarm(hhmm, repeat or None, "", None if repeat else find_date(digits, now))
                return Reply(self.alarms.confirm_text(a), intent="alarm")
        return None

    # ---------- deterministic ----------
    async def _intent(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        now = self.now()
        n = it.name
        if n in ("off", "stop") and not ctx.get("ringing"):
            self._music_off()  # "stop" over music means the music
        if n == "off":
            acts = [{"type": "stop"}, {"type": "sleep"}]  # quietly: no words, just off
            if ctx.get("ringing"):
                acts.append({"type": "alarm_stop"})
            return Reply("", acts, intent=n)
        if n == "stop":
            acts = [{"type": "stop"}]
            if ctx.get("ringing"):
                acts.append({"type": "alarm_stop"})
            return Reply("", acts, intent=n)
        if n == "snooze":
            minutes = a.get("minutes") or int(self.settings["snooze_minutes"])
            last = self.alarms.get(ctx["ringing"]) if ctx.get("ringing") else self.alarms.last_fired()
            if not ctx.get("ringing") and not last:
                return Reply("There's nothing ringing to snooze.", intent=n)
            self.alarms.snooze(last, minutes)
            return Reply(f"Okay, snoozing for {minutes} minutes.", [{"type": "alarm_stop", "quiet": True}], intent=n)
        if n == "thanks":
            return Reply(random.choice(["You're welcome.", "Any time.", "No problem.", "My pleasure."]), intent=n)
        if n == "repeat":
            return Reply(conv.last_reply or "I haven't said anything yet.", intent=n)
        if n == "more":
            if conv.pager is None:
                return None
            text, nxt = self.memory.spoken_list(conv.pager)
            conv.pager = nxt
            return Reply(text, intent="more_memory")
        if n == "carry_on":
            rest, conv.interrupted = conv.interrupted, ""
            if rest:
                return Reply(rest, intent="carry_on")
            return None  # nothing was cut off: let Claude work out what they mean
        if n == "voice":
            return self._switch_voice(a)
        if n == "music":
            if a.get("action") == "now_playing" and not (self.music and self.music.active):
                return None  # "what's that?" with nothing playing isn't about a song
            return Reply(await self._music(a), intent=n)
        if n == "volume":
            said, acts = self._set_volume(a["level"] if "level" in a else self.volume + a.get("delta", 0), conv)
            return Reply(said, acts, intent=n, follow_up=not acts)
        if n == "time":
            return Reply(f"It's {spoken_time(now)}.", intent=n)
        if n == "date":
            return Reply(f"It's {DAY_NAMES[now.weekday()]} the {ordinal(now.day)} of {now.strftime('%B')}.", intent=n)
        if n == "help":
            return Reply("I can set alarms, timers and reminders, tell you the weather, answer questions, "
                         "search the web and remember things about you. Just say hey buddy and ask.", intent=n)
        if n == "memory_list":
            text, nxt = self.memory.spoken_list(0)
            conv.pager = nxt
            return Reply(text, intent=n, follow_up=nxt is not None)
        if n == "alarm_list":
            return Reply(self._list_alarms_spoken(a.get("kind")), intent=n)
        if n == "alarm_cancel_all":
            count = self.alarms.cancel_all(a.get("kind"))
            what = a.get("kind", "alarm")
            if not count:
                return Reply(f"You don't have any {what}s set.", intent=n)
            return Reply(f"Done, I've cancelled {count} {what}{'s' if count != 1 else ''}.", intent=n)
        if n == "weather":
            when, place = a.get("when", a.get("day", "today")), a.get("place", "")
            at, ready = self.weather_ready
            other_day = re.search(r"\b(tomorrow|tonight|week|weekend|monday|tuesday|wednesday|thursday|friday|"
                                  r"saturday|sunday|next|later|days?|yesterday|last|ago|past|was|were|wind|windy|"
                                  r"gusts?|breezy|cloud|cloudy|clouds|overcast)\b", str(when or "").lower())
            if ready and not place and not other_day and time.time() - at < 2 * 3600:
                return Reply(ready, intent=n)
            return Reply(await self.weather.report(place, when), intent=n)
        if n == "timer":
            al = self.alarms.add_timer(a["seconds"], a.get("label", ""))
            return Reply(self.alarms.confirm_text(al), intent=n)
        if n == "alarm_in":
            self.alarms.add_timer(a["seconds"], "", kind="alarm")
            return Reply(f"Okay, I'll wake you in {human_duration(a['seconds'])}.", intent=n)
        if n == "alarm":
            al = self.alarms.add_alarm(a["time"], a.get("repeat") or None, a.get("label", ""), a.get("date"))
            ask = self._alarm_sound(al, conv, ctx.get("said", ""))
            if ask:
                return Reply(f"{self.alarms.confirm_text(al)} {ask}", intent="alarm_ask", follow_up=True)
            return Reply(self.alarms.confirm_text(al), intent=n)
        if n == "alarm_needs_time":
            conv.pending = {"intent": "alarm_time"}
            return Reply("What time should I set it for?", intent=n, follow_up=True)
        if n == "reminder":
            if "seconds" in a:
                al = self.alarms.add_reminder_in(a["seconds"], a["text"])
                return Reply(f"Okay, I'll remind you to {a['text']} in {human_duration(a['seconds'])}.", intent=n)
            al = self.alarms.add_alarm(a["time"], a.get("repeat") or None, a["text"], a.get("date"), kind="reminder")
            return Reply(self.alarms.confirm_text(al), intent=n)
        return None

    def add_missed(self, what: str) -> None:
        """Something nobody heard ("your 7 AM alarm", "a reminder: take the bins out"): said next time they talk."""
        self.missed.append(what)
        self.missed = self.missed[-6:]
        if self.on_missed:
            self.on_missed()

    def clear_missed(self) -> list[str]:
        missed, self.missed = self.missed, []
        if missed and self.on_missed:
            self.on_missed()
        return missed

    async def _mention_missed(self, said_by_user: str, reply: str) -> str:
        """Work "by the way, you missed your 7 AM alarm" into the reply wherever it fits best."""
        missed = self.clear_missed()
        what = "; and ".join(missed)
        fallback = f"{reply} By the way, you missed {what}."
        system = ("You are a friendly voice assistant. Work one short, natural mention into the reply below that "
                  f"the user may have missed this, said while nobody seemed to be around: {what}. Say what it was "
                  "about in full, so they don't have to ask, like \"in case you missed it earlier, ...\". Put it wherever it fits best: at the start if it matters most, in the "
                  "middle if it flows, or at the end as a 'by the way'. Keep every other fact and number in the "
                  "reply exactly. Reply with only the words to say.")
        msgs = [{"role": "system", "content": system},
                {"role": "user", "content": f'They said: "{said_by_user}"\nReply: "{reply}"'}]
        try:
            with timing.span("reword"):
                res = await asyncio.wait_for(self.llm.chat(msgs, tier="fast", max_tokens=300), timeout=4.0)
            out = (res.content or "").strip().strip('"').strip()
        except Exception as e:  # noqa: BLE001
            log.info("missed mention fell back: %s", e)
            return fallback
        digits_ok = all(n in out for n in re.findall(r"\d+", reply))
        mentioned = "miss" in out.lower()
        return out if out and digits_ok and mentioned else fallback

    async def run_check(self, task: str, label: str = "") -> str:
        """A smart reminder's moment: do the check with the tools, and give back what to say, or "" if nothing."""
        now = self.now()
        static, system = ("", await self.system_prompt()) if not self.settings["fast_haiku"] else await self.system_parts()
        system = (static + "\n" + system).strip() + (
            f"\n\nIt's {now:%A %d %B %Y, %H:%M}. Nobody has just spoken to you: this is a check the user asked you "
            f"to do at this time ({label or 'a smart reminder'}). The task: {task}\n"
            "Use your tools to find out what you need. If the task says to set something up (a reminder a few "
            "days before something is due, say), do it with set_reminder, with a real date and time. Then, if "
            "there's something worth telling them now, write exactly what to say aloud: short and friendly, saying "
            "what it's about first (\"Your Food Tech check: ...\"), including any reminder you set. If there's "
            "nothing to tell them (no homework, nothing changed), reply with exactly NOTHING.")
        tools = [t for t in TOOLS if t["function"]["name"] in CHECK_TOOLS]
        ctx: dict = {"scheduled": True}
        msgs = [{"role": "system", "content": system},
                {"role": "user", "content": f"(scheduled check: {label or task[:60]})"}]
        reply = await self._tool_loop(msgs, Conversation(), ctx, "fast", tools, task)
        text = (reply.text or "").strip()
        if not text or re.fullmatch(r"\W*nothing\W*", text, re.I) or re.fullmatch(r"\s*\[[^\]]*\]\s*", text):
            return ""
        return speakable(text, 600)

    def _alarm_sound(self, al, conv: Conversation, said: str) -> str:
        """Pick the alarm's sound: the one they named, else ask "one or two?" when there's a choice.
        Returns the question to add to the reply, or ""."""
        names = self.sounds.names() if self.sounds else []
        if al.kind != "alarm" or not names:
            return ""
        m = re.search(r"\b(?:sound|tone|ringtone|ring)\s*(?:number\s*)?(\w+)", said or "", re.I)
        n = _number_pick(m.group(1)) if m else None
        if n and 1 <= n <= len(names):
            self.alarms.set_sound(al.id, n)
            return ""
        if len(names) == 1:
            self.alarms.set_sound(al.id, 1)
            return ""
        self.alarms.set_sound(al.id, int(self.settings["default_alarm_sound"]))  # until they answer
        conv.pending = {"intent": "alarm_sound", "id": al.id}
        options = [_WORDS[i] for i in range(1, min(len(names), 9) + 1)]
        return f"Which alarm sound, {', '.join(options[:-1])} or {options[-1]}?"

    async def _check(self, question: str, answer: str, ctx: dict, conv: Conversation | None = None) -> dict:
        """A strict, separate fact-checker. Returns {"verdict": correct | not_factual | unsure | wrong, "why": ...}."""
        evidence = "\n".join(f'- Web search for "{q}": {r[:1200]}' for q, r in ctx.get("searched", [])) or "(none)"
        now = self.now()
        system = ("You are a strict fact-checker for a voice assistant's spoken answers. Decide if the answer is "
                  "accurate. Reply with JSON only: {\"verdict\": \"correct\" | \"not_factual\" | \"unsure\" | "
                  "\"wrong\", \"why\": \"short reason\"}.\n"
                  "- not_factual: chat, opinions, jokes, feelings, confirmations of tasks, or asking the user something.\n"
                  "- correct: the facts are right: supported by the evidence, or settled general knowledge you are "
                  "confident about.\n"
                  "- unsure: it depends on recent or changing facts (news, scores, prices, people's current roles, "
                  "opening times, anything after your knowledge) and there is no evidence supporting it, or you "
                  "can't tell.\n"
                  "- wrong: it contradicts the evidence or well-established facts.\n"
                  "You see the conversation so far, just as the assistant did. The question may follow on from it "
                  "(\"in what order?\", \"and after that?\"). Earlier answers and the assistant's notes about where "
                  "they came from (the user's saved timetable, their school portal, their reminders, things they "
                  "said) are facts about the user's own life: never call an answer unsure or wrong because the web "
                  "can't confirm them. An answer that only uses them is not_factual, unless it contradicts them.\n"
                  f"Today is {now.strftime('%A %d %B %Y')}. Be strict about specifics (names, numbers, dates).")
        msgs = [{"role": "system", "content": system},
                {"role": "user", "content": (f"Conversation so far:\n{conv.context_lines() or '(none)'}\n\n" if conv else "")
                 + f"Question: {question}\nAnswer: {answer}\nEvidence:\n{evidence}"}]
        try:
            with timing.span("check"):
                res = await asyncio.wait_for(self.llm.chat(msgs, tier="fast", json_mode=True, max_tokens=300),
                                             timeout=8.0)
            data = parse_json_loose(res.content or "")
        except Exception as e:  # noqa: BLE001 - a broken check mustn't block the answer
            log.info("fact-check skipped: %s", e)
            return {"verdict": "not_factual", "why": "check unavailable"}
        if not isinstance(data, dict) or data.get("verdict") not in ("correct", "not_factual", "unsure", "wrong"):
            return {"verdict": "not_factual", "why": "unclear check"}
        return data

    async def _make_sure(self, text: str, conv: Conversation, ctx: dict, reply: Reply) -> Reply:
        """Check the answer before saying it. If it doesn't hold up: search, then think hard and search,
        checking each time; if nothing holds up, say so honestly rather than guess."""
        if reply.text.rstrip().endswith("?") or reply.intent == "think_offer":
            return reply  # asking the user something: nothing to check
        verdict = await self._check(text, reply.text, ctx, conv)
        log.info("fact-check: %s (%s)", verdict.get("verdict"), verdict.get("why", ""))
        if verdict["verdict"] in ("correct", "not_factual"):
            ctx["checked"] = "correct" if verdict["verdict"] == "correct" else ""
            return reply
        say = ctx.get("say")
        if say:
            await say(random.choice(["Let me double-check that.", "Hang on, let me make sure that's right.",
                                     "One sec, I want to be sure about this."]))
            ctx["said_while"] = True
        for attempt in ("search", "think"):
            why = verdict.get("why", "")
            note = f"A fact-check said your answer \"{reply.text[:300]}\" was {verdict['verdict']}: {why}"
            if attempt == "think":
                ctx["thought"] = True
            retry = await self._llm(text, conv, ctx, tier="smart" if attempt == "think" else "fast",
                                    allow_think=False, note=note, force_search=True)
            if not retry.text:
                continue
            verdict = await self._check(text, retry.text, ctx, conv)
            log.info("fact-check after %s: %s (%s)", attempt, verdict.get("verdict"), verdict.get("why", ""))
            if verdict["verdict"] in ("correct", "not_factual"):
                ctx["checked"] = "correct" if verdict["verdict"] == "correct" else ""
                retry.intent = "llm_deep" if attempt == "think" else retry.intent
                return retry
        ctx["checked"] = "gave_up"
        return Reply("Sorry, I've had a proper look, on the web and thinking it through, and I couldn't find solid "
                     "information on that. I'd rather not guess.", reply.actions, model=reply.model, intent="llm")

    # ---------- emailing, texting and calling people (Dec 2026) ----------
    async def _contact(self, a: dict, conv: Conversation) -> tuple[str, str, list]:
        """Find who they mean and get it ready; it's only sent after they say yes (_send_pending)."""
        from .contacts import find
        how, who = a.get("how", "text"), str(a.get("who", "")).strip()
        book = getattr(self, "contacts", None)
        if book is None or not book.list():
            return ("error: no contacts saved yet. Tell them to add people in Buddy's settings, Contacts tab "
                    "(name, how they know them, number, email)."), "", []
        people = "\n".join(m.text for m in self.memory.list() if m.category == "people")  # just that category
        c = await find(book, who, self.llm, people)
        if c is None:
            return (f"error: no contact matches '{who}'. Contacts: {book.summary()}. Ask who they mean, or say they "
                    "can add them in Buddy's settings, Contacts tab."), "", []
        message = str(a.get("message", "")).strip()
        if how == "call":
            if c.group:
                return "error: Buddy can't call a group. Offer to text the group, or call one person.", "", []
            if not c.phone:
                return f"error: no phone number saved for {c.name}. They can add it in Buddy's settings, Contacts.", "", []
            conv.pending = {"intent": "send", "how": "call", "id": c.id}
            return "ok: asked them to confirm", f"Call {c.name} now?", []
        if not message:
            return f"error: ask them what to say to {c.name}", "", []
        if how == "email":
            if c.group or not c.email:
                return (f"error: no email address saved for {c.name}"
                        + (f" (you could text them: {', '.join(c.has())})" if c.has() else "")
                        + ". They can add it in Buddy's settings, Contacts."), "", []
            missing = self.messenger.email_ready()
            if missing:
                return f"error: email isn't set up. Tell them: {missing}", "", []
            subject = str(a.get("subject", "")).strip()
            conv.pending = {"intent": "send", "how": "email", "id": c.id, "message": message, "subject": subject}
            return "ok: read back, waiting for yes", f'Here\'s the email to {c.name}: "{message}". Shall I send it?', []
        if c.group:
            return ("error: Buddy can't text a group chat: its phone line texts one person at a time. Offer to "
                    "text one of them."), "", []
        if not c.phone:
            return (f"error: no mobile number saved for {c.name}"
                    + (" (you could email them)" if c.email else "") + ". They can add it in Buddy's settings."), "", []
        conv.pending = {"intent": "send", "how": "text", "id": c.id, "message": message}
        return "ok: read back, waiting for yes", f'Here\'s the message to {c.name}: "{message}". Send it?', []

    async def _text_quick(self, text: str, conv: Conversation, ctx: dict) -> Reply | None:
        """ "Text Nokia hello": the longest run of words after "text" that is one saved contact is who; the rest is
        the message, word for word. One read-back, then it's sent on a yes (Dec 2026: Claude asked "shall I send
        it?" itself and then the read-back asked again)."""
        m = TEXT_REQUEST.match(text.strip())
        book = getattr(self, "contacts", None)
        if not m or book is None:
            return None
        words = m.group(1).split()
        for n in range(min(4, len(words) - 1), 0, -1):
            who = " ".join(words[:n]).strip(",.:")
            if len(book.match(who, strict=True)) != 1:
                continue
            message = TEXT_JOIN.sub("", " ".join(words[n:])).strip()
            if len(message) < 2:
                return None
            message = message[0].upper() + message[1:]
            _, confirm, _ = await self._contact({"how": "text", "who": who, "message": message}, conv)
            ctx.setdefault("tools", []).append("contact_someone")
            return Reply(confirm, intent="send", follow_up=True) if confirm else None
        return None

    async def _call_quick(self, text: str, conv: Conversation, ctx: dict) -> Reply | None:
        """ "Call Nokia" for a saved contact: asked and answered without Claude."""
        m = CALL_REQUEST.match(text.strip())
        book = getattr(self, "contacts", None)
        if not m or book is None or len(book.match(m.group(1))) != 1:
            return None
        _, confirm, _ = await self._contact({"how": "call", "who": m.group(1)}, conv)
        ctx.setdefault("tools", []).append("contact_someone")
        return Reply(confirm, intent="send", follow_up=True) if confirm else None

    async def _send_pending(self, text: str, p: dict) -> Reply | None:
        from .messaging import SendError
        t = text.strip().lower()
        if NO.search(t) or re.search(r"\b(cancel|don'?t send|stop|wait|hold on|never mind|forget it)\b", t):
            return Reply("Okay, I haven't sent it." if p["how"] != "call" else "Okay, no call.", intent="send")
        # A plain yes only: "yes, but add..." is a change, so it's redone rather than sent as it was.
        if not ((YES.search(t) or re.search(r"\b(send( it)?|call (him|her|them)|go)\b", t))
                and len(t.split()) <= 5 and not re.search(r"\b(but|change|instead|add|actually|say|make it)\b", t)):
            return None
        c = self.contacts.get(p["id"]) if getattr(self, "contacts", None) else None
        if c is None:
            return Reply("Sorry, I can't find that contact any more.", intent="send")
        try:
            if p["how"] == "call":
                if not self.messenger.line_ready():
                    return Reply("Buddy's phone line isn't set up yet. In my settings, open the Phone line tab.",
                                 intent="send")
                # The hub rings them through Buddy's phone line; you talk through the desk unit.
                return Reply(f"Calling {c.name}.", [{"type": "sound", "name": "calling"},
                                                    {"type": "call", "name": c.name, "phone": c.phone}],
                             intent="send")
            if p["how"] == "email":
                await self.messenger.email(c.email, p.get("subject", ""), p["message"])
                return Reply(f"Sent the email to {c.name}.", [{"type": "sound", "name": "message_sent"}],
                             intent="send")
            sid = await self.messenger.text(c.phone, p["message"])
            return Reply(f"Sent to {c.name}.", [{"type": "sound", "name": "message_sent"},
                                                {"type": "sent_text", "name": c.name, "phone": c.phone, "sid": sid}],
                         intent="send")
        except SendError as e:
            return Reply(str(e), intent="send")

    # ---------- Wi-Fi by voice ----------
    def _school_task(self, what: str, detail: str) -> str:
        portal = self.settings["school_portal_url"] or "the Bromcom student portal (search for the Bromcom " \
            "student login" + (f" for {self.settings['school_name']}" if self.settings["school_name"] else "") + ")"
        jobs = {
            "homework": "Open the Homework section from the menu. If a subject was asked about (e.g. Food Tech), pick "
                        "that subject in the homework page's subject filter first, and only open that subject's homework. "
                        "To see what a piece involves, click its pencil icon (the item marked '(icon: pencil)'), read it, "
                        "then go back. Don't ask the user anything: decide yourself (skip subjects they said they don't "
                        "care about). In the summary keep it SHORT and spoken: for each piece one sentence: subject, due "
                        "day, and what to do in a few words (a summary, not the teacher's whole text; mention attached "
                        "lists like ingredients only if they asked). Soonest first. Leave out anything due today or "
                        "earlier, and anything "
                        f"already handed in: only due {(self.now() + __import__('datetime').timedelta(days=1)):%A %d %B} "
                        "or later.",
            "today": f"Find today's ({self.now():%A %d %B}) timetable: each lesson in order with the time, subject, "
                     "teacher and room, plus any homework due today.",
            "timetable": "Find the timetable (the day they asked about, or this week): lessons with times and rooms.",
            "other": "Find what they asked about.",
        }
        accts = self.online.logins.account_list() if self.online and self.online.logins else []
        school = next((a for a in accts if re.search(r"school|bromcom|\.sch\.|\.school\b", f"{a['label']} {a['email']}", re.I)), None)
        acct = f" Their school account is {school['email']} (saved as \"{school['label']}\")." if school else ""
        return (f"On the user's school portal: {portal}.{acct} Sign in with the school account (use 'Sign in with Google' "
                "or 'Sign in with Microsoft' if offered: the school account may already be signed in to this browser; "
                "if it asks for an email or password, use fill_login with their school account, or ask_user for them and "
                f"save_login as their \"school email\" once it works). {jobs.get(what, jobs['other'])} {detail}".strip()
                + " In the summary, say it like a friend would, briefly, most urgent first.")

    async def _wifi_tool(self, a: dict, conv: Conversation) -> tuple[str, str, list]:
        if self.wifi is None or not self.wifi.devices():
            return "The desk unit isn't connected, so its Wi-Fi can't be changed right now.", "", []
        if a.get("action") == "scan" or not self.wifi.last_scan:
            nets = await self.wifi.wifi_scan()
            if nets is None:
                return "The desk unit didn't answer the Wi-Fi scan. Ask them to try again in a moment.", "", []
            if a.get("action") == "scan":
                current = self.wifi.wifi_current or "nothing"
                names = "; ".join(f"{n['ssid']} ({'no password' if n['open'] else 'password'})" for n in nets[:12])
                return (f"Currently on {current}. Networks nearby, strongest first: {names or 'none found'}. "
                        "Read out the first few names (not all) and ask which one."), "", []
        want = str(a.get("ssid", "")).strip()
        nets = self.wifi.last_scan or []
        match = next((n for n in nets if n["ssid"] == want), None) or next(
            (n for n in nets if n["ssid"].lower() == want.lower()), None) or next(
            (n for n in nets if want.lower() and want.lower() in n["ssid"].lower()), None)
        if not match:
            return (f"No network called '{want}' is in range. Networks nearby: "
                    + ", ".join(n["ssid"] for n in nets[:8]) + ". Ask which one they meant."), "", []
        ssid = match["ssid"]
        if match["open"]:
            await self.wifi.wifi_join(ssid, "")
            return "joining", self._joining_line(ssid), []
        conv.pending = {"intent": "wifi_pass", "ssid": ssid, "chars": [], "stage": "spell"}
        # wifi_join is an action tool: this line is said as it is, with no second trip to Claude.
        return "asking for the password", (f"{ssid} needs a password. Tell me it one character at a time. Say "
                                            "'capital' for capital letters, and 'done' when you've finished. "
                                            "What's the first one?"), []

    @staticmethod
    def _joining_line(ssid: str) -> str:
        return (f"Okay, joining {ssid} now. I'll go quiet for a moment. If your Mac is on {ssid} too, "
                "I'll be straight back; if not, I'll come back once I'm on a network your Mac is on.")

    async def _wifi_password(self, text: str, conv: Conversation, p: dict) -> Reply:
        """Spelling the Wi-Fi password, a character at a time. All on this computer: none of it goes to
        Claude or into the conversation history."""
        from .spelling import correct, describe, parse_chars, read_back
        t = re.sub(r"[.!?]", "", intents.strip_wake(text).lower()).strip()
        chars, ssid = p["chars"], p["ssid"]

        def again(line: str) -> Reply:
            conv.pending = p
            return Reply(line, intent="wifi_pass", follow_up=True)

        if re.fullmatch(r"(cancel|never ?mind|stop|forget it|forget about it|leave it|quit)( it)?( please)?", t):
            return Reply("Okay, I'll stay on the Wi-Fi I'm on.", intent="wifi_pass")
        if re.fullmatch(r"(start (again|over)|restart|clear( it)?|from the (start|beginning))", t):
            p.update(chars=[], stage="spell")
            return again("Okay, from the start. What's the first character?")
        if p["stage"] == "spell":
            if re.fullmatch(r"(done|i'?m done|that'?s (it|all)|finished|i'?ve finished|end|that is it|that'?s everything)", t):
                if not chars:
                    return again("I haven't got any characters yet. What's the first one?")
                p["stage"] = "confirm"
                return again(f"Here's what I've got: {read_back(chars)}. That's {len(chars)} characters. "
                             "Is that right? Say yes to join, or tell me what to change, like 'number 3 should "
                             "be capital D'.")
            if re.fullmatch(r"(undo|delete( that| the last one)?|back|go back|remove( that| the last one)?|"
                            r"scratch that|oops|no that'?s wrong|wrong)", t):
                if chars:
                    gone = chars.pop()
                    return again(f"Took out {describe(gone)}. Next one?")
                return again("There's nothing to take out yet. What's the first character?")
            new = parse_chars(text)
            if not new:
                return again("Sorry, I didn't catch that. Say one character, like 'capital D', 'small d' or "
                             "'number 3', or say done.")
            chars.extend(new)
            return again(f"Yes, {read_back(new)}. Next?")
        # stage "confirm": read back, change bits, then join
        if re.fullmatch(r"(yes|yeah|yep|correct|that'?s (right|correct)|right|join( it)?|go( for it)?|yes please|"
                        r"perfect|spot on)", t):
            await self.wifi.wifi_join(ssid, "".join(chars))
            return Reply(self._joining_line(ssid), intent="wifi_pass")
        fixed = correct(chars, text)
        if fixed is None:
            return again("Sorry, I didn't get which bit to change. Say something like 'number 3 should be a "
                         "capital D', 'delete the last one', or 'start again'. Or say yes to join.")
        p["chars"], done = fixed
        return again(f"{done}. Now it's: {read_back(p['chars'])}. Is that right?")

    async def check_after(self, text: str, conv: Conversation, ctx: dict, said: str) -> Reply | None:
        """A streamed answer can't be fact-checked before it's said, so it's checked just after.
        Returns a correction to say, or None if it held up."""
        ctx.pop("on_text", None)  # anything from here is said separately, not streamed into the answer
        ctx["say"] = None  # no "let me double-check" while Buddy may still be talking
        original = Reply(said, intent="llm")
        checked = await self._make_sure(text, conv, ctx, original)
        if checked is original:
            return None
        fixed = speakable(checked.text)
        conv.add("assistant", fixed, "A correction: my first answer didn't pass my fact-checker.")
        conv.last_reply = fixed
        return Reply("Actually, I've double-checked that. " + fixed, checked.actions, model=checked.model,
                     intent="correction")

    # ---------- the conversation: summaries so it never just forgets ----------
    async def summarize(self, lines: list[dict], before: str = "", words: int = 180) -> str:
        """A summary of some conversation lines (merged with an earlier summary). Falls back to a plain trimmed
        transcript if Claude can't be reached, so nothing is ever simply lost."""
        name, user = self.settings["assistant_name"] or "Buddy", self.settings["user_name"] or "the user"
        text = "\n".join(f'{name if m["role"] == "assistant" else (m.get("speaker") or user)}: {m["content"]}'
                         + (f' [{m["note"]}]' if m.get("note") else "") for m in lines)
        if not text.strip():
            return before
        msgs = [{"role": "system", "content": SUMMARY_PROMPT.format(name=name, user=user, words=words)},
                {"role": "user", "content": (f"Earlier notes:\n{before}\n\n" if before else "") + f"Conversation:\n{text}"}]
        try:
            res = await asyncio.wait_for(self.llm.chat(msgs, tier="fast", max_tokens=600), timeout=20.0)
            out = (res.content or "").strip()
            if out:
                return out
        except Exception as e:  # noqa: BLE001
            log.info("conversation summary failed, keeping the words instead: %s", e)
        return ((before + "\n") if before else "") + text[-1500:]

    async def compact(self, conv: Conversation) -> None:
        """Fold the oldest lines into the running summary once the conversation gets long."""
        if conv.compacting or len(conv.history) <= COMPACT_AT:
            return
        conv.compacting = True
        try:
            chunk = conv.history[:COMPACT_CHUNK]
            summary = await self.summarize(chunk, conv.summary)
            if conv.history[:COMPACT_CHUNK] == chunk:  # still the same lines (it wasn't ended meanwhile)
                conv.history = conv.history[COMPACT_CHUNK:]
                conv.summary = summary
                conv.save()
        finally:
            conv.compacting = False

    async def end_conversation(self, conv: Conversation) -> None:
        """After a long quiet: keep a summary of the whole conversation for later today, then start afresh."""
        if not conv.history and not conv.summary:
            return
        lines = list(conv.history)
        summary = await self.summarize(lines, conv.summary, words=120) if lines else conv.summary
        conv.end(summary)

    async def _reword(self, said_by_user: str, reply: str) -> str | None:
        """Say a quick, ready-made reply in Buddy's own words so it doesn't sound the same every time.
        Facts stay exact. Falls back to the original if Claude is slow or unavailable. None: the reply
        doesn't answer what they asked (e.g. today's weather when they asked about tomorrow)."""
        user = self.settings["user_name"] or "the user"
        system = (f"You are {self.settings['assistant_name']}, {user}'s voice assistant and friend, in their bedroom. "
                  "Reword the reply below so it sounds natural, warm and a bit different each time, like a mate "
                  "talking. Keep every fact exactly: times, dates, numbers, names, temperatures. Keep it about as "
                  "short as the original (for quick tasks, a few words). If it's about a problem, be kind and "
                  "relaxed about it and keep any instruction in it. British English. Spoken aloud: no lists, "
                  "markdown or emojis. Reply with only the words to say. If the reply plainly doesn't answer what they "
                  "asked (for example they asked about tomorrow or another day and it's about today), don't "
                  f"explain or apologise: reply with exactly {MISMATCH}.")
        msgs = [{"role": "system", "content": system},
                {"role": "user", "content": f'They said: "{said_by_user}"\nReply to reword: "{reply}"'}]
        try:
            with timing.span("reword"):
                res = await asyncio.wait_for(self.llm.chat(msgs, tier="fast", max_tokens=200), timeout=4.0)
        except (asyncio.TimeoutError, LLMError, Exception) as e:  # noqa: BLE001 - never lose the reply
            log.info("rewording skipped: %s", e)
            return reply
        out = (res.content or "").strip().strip('"').strip()
        if out.strip(". ").upper() == MISMATCH:
            return None
        # Never let a reword drop a number (a time, a temperature) that was in the original.
        if not out or any(n not in out for n in re.findall(r"\d+", reply)):
            return reply
        return out

    def _set_volume(self, level: int, conv: Conversation, sure: bool = False) -> tuple[str, list[dict]]:
        """(what to say, what to do). Going up into the danger zone isn't done until they say yes."""
        level = loudness.clamp(level)
        if loudness.dangerous(level, self.volume) and not sure:
            conv.pending = {"intent": "loud", "level": level}
            return (f"{level} is in the danger zone, it'll be really loud unless your radio's turned down. "
                    "Are you sure?"), []
        self.volume = level
        self.settings.update({"volume": level})
        return f"Volume {level}." if level else "", [{"type": "volume", "level": level}]

    def _music_off(self) -> None:
        if self.music is not None and self.music.active:
            self.music.pause()

    async def _music(self, a: dict) -> str:
        """The music folder. Returns what to say ("" for pause and skip: the music says it all)."""
        mu = self.music
        if mu is None:
            return "My music isn't set up yet."
        try:
            act = a.get("action", "play")
            if act == "play":
                query = re.sub(r"\s*\b(on|from|off|using|with) spotify\b", "", a.get("query") or "", flags=re.I).strip()
                asked = bool(a.get("spotify")) or query != (a.get("query") or "").strip()
                said = await mu.play(query, a.get("kind", ""), shuffle=bool(a.get("shuffle")))
                return f"I can't use Spotify any more. {said}".strip() if asked else said
            if act == "resume":
                said = await mu.play()
                return f"I can't use Spotify any more. {said}".strip() if a.get("spotify") else said
            if act in ("shuffle", "unshuffle"):
                return await mu.shuffle(act == "shuffle")
            if act == "pause":
                return mu.pause()
            if act in ("next", "previous"):
                return mu.skip(back=act == "previous")
            if act == "volume":
                return mu.set_volume(a.get("volume_percent", 50))
            if act == "now_playing":
                return mu.now_playing()
            if act == "list":
                await mu.scan(if_older_s=5)
                return mu.library.summary()
            if act == "download":
                return mu.free.start(a.get("query", ""), a.get("count") or 25)
            return "I'm not sure how to do that with the music."
        except MusicError as e:
            return str(e)
        except Exception as e:  # noqa: BLE001 - say what happened instead of a vague "something went wrong"
            log.exception("music request failed")
            mu.error = f"{type(e).__name__}: {e}"[:200]
            return "Sorry, the music tripped up there. Give it another go?"

    def _switch_voice(self, a: dict) -> Reply:
        voices = [v for v in (self.settings["voices"] or []) if isinstance(v, dict) and (v.get("id") or "").strip()]
        if len(voices) < 2 and not a.get("name"):
            return Reply("You've only got one voice set up. Add more in Controls, under Voices.", intent="voice")
        current = next((i for i, v in enumerate(voices) if v["id"].strip() == self.settings["elevenlabs_voice_id"]), -1)
        if "number" in a:
            if not 1 <= a["number"] <= len(voices):
                return Reply(f"I've only got {len(voices)} voices.", intent="voice")
            i = a["number"] - 1
        elif "name" in a:
            want = a["name"].lower().strip()
            i = next((j for j, v in enumerate(voices) if (v.get("name") or "").lower().strip() == want), None)
            if i is None:
                i = next((j for j, v in enumerate(voices) if want in (v.get("name") or "").lower()), None)
            if i is None:
                return Reply(f"I haven't got a voice called {a['name']}.", intent="voice")
        else:
            i = (current + a.get("step", 1)) % len(voices)
        v = voices[i]
        self.settings.update({"elevenlabs_voice_id": v["id"].strip()})
        name = (v.get("name") or "").strip()
        return Reply(f"How's this? This is {name}." if name else f"How's this? This is voice {i + 1}.", intent="voice")

    def _list_alarms_spoken(self, kind: str | None = None) -> str:
        now = time.time()
        items = [x for _, x in self.alarms.upcoming(now, horizon_s=400 * 86400, limit=100)]
        seen, uniq = set(), []
        for x in items:
            if x.id not in seen:
                seen.add(x.id)
                uniq.append(x)
        if kind == "timer":
            uniq = [x for x in uniq if x.kind == "timer"]
            if not uniq:
                return "You don't have any timers running."
        if not uniq:
            return "You don't have any alarms, timers or reminders set."
        descs = [self.alarms.describe(x, now) for x in uniq[:6]]
        head = f"You have {len(uniq)}: " if len(uniq) > 1 else "You have "
        body = ", ".join(descs[:-1]) + (", and " if len(descs) > 1 else "") + descs[-1]
        more = f" Plus {len(uniq) - 6} more." if len(uniq) > 6 else ""
        return head + body + "." + more

    # ---------- the model ----------
    async def system_prompt(self) -> str:
        now = self.now()
        user = self.settings["user_name"]
        return SYSTEM.format(
            name=self.settings["assistant_name"],
            user_ref=f"{user}'s" if user else "the user's", user_obj=user or "them",
            now=f"{DAY_NAMES[now.weekday()]} {now.day} {now.strftime('%B %Y')}, {now.strftime('%H:%M')} "
                f"({self.settings['timezone']})",
            place=self.settings["location_name"],
            weather=await self.weather.context_line(),
            memories=self.memory.render_for_prompt(1800),
        )

    def overhear(self, text: str) -> None:
        """Something was said near Buddy to someone else: kept a few minutes, so Buddy knows they're not alone."""
        self.overheard = [o for o in self.overheard if time.time() - o[0] < OVERHEARD_KEEP_S][-7:] + [(time.time(), text)]

    async def system_parts(self) -> tuple[str, str]:
        """(the fixed part, cached; the part that changes every turn) of the quick system prompt."""
        now = self.now()
        user = self.settings["user_name"]
        static = SYSTEM_STATIC.format(name=self.settings["assistant_name"],
                                      user_ref=f"{user}'s" if user else "the user's")
        dynamic = SYSTEM_DYNAMIC.format(
            now=f"{DAY_NAMES[now.weekday()]} {now.day} {now.strftime('%B %Y')}, {now.strftime('%H:%M')} "
                f"({self.settings['timezone']})",
            place=self.settings["location_name"],
            weather=await self.weather.context_line(),
            memories=self.memory.render_for_prompt(1800))
        from .school_calendar import SchoolCalendar
        from datetime import timedelta as _td
        cal = SchoolCalendar(self.settings.data_dir)
        school = [f"Today: {cal.note(now.date()) or ('a school day' if cal.is_school_day(now.date()) else 'the weekend')}",
                  f"Tomorrow: {cal.note(now.date() + _td(days=1)) or ('a school day' if cal.is_school_day(now.date() + _td(days=1)) else 'the weekend')}"]
        dynamic += "\nSchool (Christ's School): " + " ".join(school)
        book = getattr(self, "contacts", None)
        if book is not None and book.list():
            # Just names and what's saved (never the numbers): enough to say "your dad, mum or sister?" at once.
            dynamic += ("\nContacts you can email, text or call (contact_someone): " + book.summary() + ".")
        return static, dynamic

    async def _llm(self, text: str, conv: Conversation, ctx: dict, tier: str = "fast",
                   allow_think: bool = True, note: str = "", force_search: bool = False) -> Reply:
        if THINK_REQUEST.search(text):
            tier = "smart"
        if tier == "smart":
            ctx["thought"] = True
            await say_while(ctx, "think")
        fast = bool(self.settings["fast_haiku"])
        if fast:
            static, system = await self.system_parts()
        else:
            static, system = "", await self.system_prompt()
        if conv.cooking:
            system += (f"\nCooking mode is on: they're cooking {conv.cooking}. Be their kitchen helper: first ask what "
                       "you need (how many people, what ingredients and kit they have), one question at a time. Then "
                       "give ONE step at a time, short and exact (amounts, heat, how long), and wait for them to say "
                       "next or done. For every step that takes time, call set_timer with a clear label (e.g. 'pasta', "
                       "'onions') and say how long. Tell them what it should look like when it's ready. When it's all "
                       "done, call cooking with action stop.")
        if note:
            system += (f"\nYour quick first try at this just failed: \"{note}\". Be persistent: try another wording "
                       "or spelling, use web_search to pin down the right name if that would help, then use the tool "
                       "again. If it still doesn't work after a couple of goes, say briefly and kindly what you tried.")
        if force_search:
            system += ("\nYour last answer to this didn't pass a fact-check. Use web_search to get current, reliable "
                       "facts before answering, and only say what the results support.")
        if ctx.get("hint"):
            # Something Buddy noticed (e.g. trouble hearing): offered once, gently, never pushed.
            system += f"\nWorth offering once, briefly, after you answer: {ctx['hint']} Only change anything if they say yes."
            ctx["hint_used"] = True
        if ctx.get("speaker") or ctx.get("present"):
            system += ("\nSeveral people can talk to you; you know them by voice. Their lines start with their name "
                       "in brackets, or [unknown voice]. Keep track of who said what, answer the person talking now "
                       "(an unknown voice too: always reply normally), and use what each person told you for them, "
                       "not for someone else. Never write notes in brackets: everything you write is said aloud.")
            if ctx.get("present"):
                system += f"\nHeard in the last 15 minutes: {', '.join(ctx['present'])}."
        overheard = [(t, said) for t, said in self.overheard if time.time() - t < OVERHEARD_KEEP_S]
        if overheard:
            # Dec 2026: Buddy answered lines meant for their mum, then said it "did wonder" and left them to it.
            system += ("\nSomeone else is with them: you just heard them talking to another person and stayed quiet "
                       "(it wasn't for you): " + "; ".join(f'"{said[:150]}" ({ago_words(time.time() - t)} ago)'
                                                          for t, said in overheard[-4:])
                       + ". If they ask, say yes, you noticed, and what you heard. Now they're talking to you again: "
                       "carry on with anything left open (a question you asked, something half set up). Don't say "
                       "you'll leave them to it.")
        if conv.dropped:
            system += ("\nTopics the user asked you to drop (don't bring them up again unless they do): "
                       + "; ".join(conv.dropped[-6:]) + ".")
        earlier = conv.earlier_text()
        if earlier:
            system += ("\nEarlier conversations today (summaries; use them if they refer back, otherwise don't bring "
                       f"them up):\n{earlier}")
        if conv.summary:
            system += f"\nThe start of this conversation, summarised (the rest follows word for word):\n{conv.summary}"
        messages = ([{"role": "system", "content": static, "cache": True}] if static else []) + \
            [{"role": "system", "content": system}]
        prev_t = None
        for m in conv.history[-SEND_MESSAGES:]:
            content = m["content"]
            if m.get("speaker"):
                content = f"[{m['speaker']}] {content}"
            if m.get("note"):
                content = f"[[note, not spoken: {m['note'].replace(']]', '] ]')}]]\n{content}"
            t = m.get("t")
            if t and prev_t and t - prev_t > 60:
                content = f"({ago_words(t - prev_t)} later) {content}"
            prev_t = t or prev_t
            messages.append({"role": m["role"], "content": content})
        gap = time.time() - prev_t if prev_t else 0
        if gap > 60:
            text = f"({ago_words(gap)} later) {text}"
        if gap > 45:
            # Said in the system prompt as well: Haiku tended to miss the marker and treat a line from ten minutes
            # ago as "what I just said".
            messages[1 if static else 0]["content"] += (
                f"\nTiming: the last line before this new message was said {ago_words(gap)} ago. \"Just now\" or "
                "\"what I just said\" means the last half minute or so: nothing was said then, so say so honestly "
                "(e.g. \"Not just now, but about ten minutes ago you said ...\").")
        messages.append({"role": "user", "content": f"[{ctx['speaker']}] {text}" if ctx.get("speaker") else text})
        tools = TOOLS if allow_think else [t for t in TOOLS if t["function"]["name"] != "think_harder"]
        try:
            return await self._tool_loop(messages, conv, ctx, tier, tools, text)
        except LLMError as e:
            log.warning("LLM failed: %s", e)
            err = str(e)
            if "No Claude API key" in err:
                return Reply("I need a Claude API key before I can answer that. You can add one in the web page "
                             "settings.", intent="llm_error")
            if "no credit" in err:
                return Reply("My Claude account has run out of credit. You can top it up at console dot "
                             "anthropic dot com. Alarms, timers and the weather still work.", intent="llm_error")
            if "didn't accept" in err:
                return Reply("Claude didn't accept my key. Have a look at the key in the web page settings.",
                             intent="llm_error")
            return Reply("Ah, my brain's having a little wobble right now. Give it a minute and ask me again. "
                         "Alarms, timers and the weather still work fine though.", intent="llm_error")

    async def _tool_loop(self, messages: list[dict], conv: Conversation, ctx: dict, tier: str,
                         tools: list[dict], request: str) -> Reply:
        actions: list[dict] = []
        confirmations: list[str] = []
        model = ""
        intent = "llm_deep" if tier == "smart" else "llm"
        on_text = ctx.get("on_text")  # speak the answer as it's written (speech.SpeechStream.feed)
        spoke: list[str] = []  # everything said so far, over all rounds
        for _ in range(6):  # room to try again when a tool comes back empty
            heard: list[str] = []

            def tap(delta: str) -> None:
                if not heard and spoke and delta and not delta[0].isspace():
                    delta = " " + delta  # a new round starts a new sentence ("I'm sure. Right...", not "sure.Right")
                heard.append(delta)
                spoke.append(delta)
                on_text(delta)

            with timing.span("haiku"):
                res = await self.llm.chat(messages, tier=tier, tools=tools,
                                          max_tokens=900 if tier == "smart" else (400 if self.settings["fast_haiku"] else 500),
                                          **({"on_text": tap} if on_text else {}))
            model = res.model
            if not res.tool_calls:
                text = res.content or " ".join(confirmations)
                return Reply(text, actions, model=model, intent=intent, streamed=bool(heard) and bool(res.content))
            names = [c["function"]["name"] for c in res.tool_calls]
            if "think_harder" in names and tier != "smart":
                # A harder one: "one sec", then the smarter model answers it (no asking first, since Dec 2026).
                return await self._llm(request, conv, ctx, tier="smart", allow_think=False)
            messages.append(res.assistant_message)
            info_needed = False
            for call in res.tool_calls:
                name = call["function"]["name"]
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                if name == "go_quiet":  # turn off without a word, like "off"
                    self._music_off()
                    return Reply("", actions + [{"type": "stop"}, {"type": "sleep"}], model=model, intent="off")
                if name == "drop_topic":
                    topic = str(args.get("topic", "")).strip()[:80]
                    if topic and topic not in conv.dropped:
                        conv.dropped.append(topic)
                result, confirm, acts = await self._run_tool(name, args, conv, ctx) if name != "drop_topic" else (
                    f"Noted: leave '{args.get('topic', '')}' alone from now on. Acknowledge in a few words and move on.",
                    "", [])
                actions += acts
                if confirm:
                    confirmations.append(confirm)
                if name not in ACTION_TOOLS and not (name == "wifi" and confirm):
                    info_needed = True  # (a Wi-Fi join or password question is said as it is)
                messages.append({"role": "tool", "tool_call_id": call.get("id", name), "content": result})
                if name not in ("wifi",):  # (a Wi-Fi password never goes in the history)
                    shown = {k: v for k, v in args.items() if v not in ("", None, [], {})}
                    ctx.setdefault("tool_log", []).append(
                        f"{name}({json.dumps(shown, ensure_ascii=False)[:160]}) -> {str(result)[:160]}")
            if not info_needed and confirmations and not ctx.get("scheduled"):
                # (a scheduled check still writes its own message: what it found, and the reminder it set)
                # Every call was an action with its own confirmation: skip a second model round trip.
                return Reply(" ".join(confirmations), actions, model=model, intent="llm_tools")
        return Reply(" ".join(confirmations) or "Oops, I got myself a bit tangled up there. Mind asking me that again?", actions,
                     model=model, intent="llm_tools")

    async def _run_tool(self, name: str, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        """Returns (result for the model, spoken confirmation or '', device actions)."""
        ctx.setdefault("tools", []).append(name)
        try:
            if name == "set_alarm":
                al = self.alarms.add_alarm(a["time"], a.get("repeat") or None, a.get("label", ""), a.get("date") or None)
                c = self.alarms.confirm_text(al)
                ask = self._alarm_sound(al, conv, f"sound {a['sound']}" if a.get("sound") else ctx.get("said", ""))
                if ask:
                    c = f"{c} {ask}"
                return f"ok id={al.id}: {c}", c, []
            if name == "set_timer":
                al = self.alarms.add_timer(int(a["seconds"]), a.get("label", ""))
                c = self.alarms.confirm_text(al)
                return f"ok id={al.id}", c, []
            if name == "set_reminder":
                if a.get("in_seconds"):
                    al = self.alarms.add_reminder_in(int(a["in_seconds"]), a["text"])
                    c = f"Okay, I'll remind you to {a['text']} in {human_duration(int(a['in_seconds']))}."
                elif a.get("time"):
                    al = self.alarms.add_alarm(a["time"], a.get("repeat") or None, a["text"], a.get("date") or None,
                                               kind="reminder")
                    c = self.alarms.confirm_text(al)
                else:
                    return "error: need time or in_seconds; ask the user when", "", []
                return f"ok id={al.id}", c, []
            if name == "schedule_check":
                if ctx.get("scheduled"):
                    return "error: you can't set up a new check from inside a check; use set_reminder", "", []
                al = self.alarms.add_check(a["time"], a["task"], a.get("repeat") or None, a.get("label", ""),
                                           a.get("date") or None)
                c = self.alarms.confirm_text(al)
                return f"ok id={al.id}: {c}", c, []
            if name == "contact_someone":
                return await self._contact(a, conv)
            if name == "list_alarms":
                now = time.time()
                rows = [f"{x.id}: {self.alarms.describe(x, now)}" for x in self.alarms.list()]
                return "\n".join(rows) or "none", "", []
            if name == "cancel_alarm":
                if a.get("all_of_kind"):
                    k = a["all_of_kind"]
                    count = self.alarms.cancel_all(None if k == "all" else k)
                    return f"cancelled {count}", f"Done, cancelled {count}." if count else "There was nothing to cancel.", []
                gone = [self.alarms.cancel(i) for i in a.get("ids", [])]
                gone = [g for g in gone if g]
                if not gone:
                    return "error: no such id; call list_alarms", "", []
                c = "Cancelled " + " and ".join(self.alarms.describe(g) for g in gone) + "."
                return "cancelled", c, []
            if name == "get_weather":
                when = a.get("when") or a.get("day") or "today"
                return await self.weather.report(a.get("place", ""), when), "", []
            if name == "remember":
                m, created = self.memory.add(a["text"], a.get("category", "other"), pinned=True, source="user")
                return f"saved as #{m.id}", "Got it, I'll remember that." if created else "I already knew that, I've updated it.", []
            if name == "forget":
                removed = self.memory.delete([int(i) for i in a.get("ids", [])])
                if not removed:
                    return "error: no such id", "", []
                what = removed[0].text.rstrip(".") if len(removed) == 1 else f"{len(removed)} things"
                return "deleted", f"Okay, I've forgotten that: {what}." if len(removed) == 1 else f"Okay, I've forgotten {what}.", []
            if name == "update_memory":
                m = self.memory.update(int(a["id"]), a["text"])
                return ("updated", f"Updated. It now says: {m.text}", []) if m else ("error: no such id", "", [])
            if name == "clear_memory":
                if a.get("confirmed") and time.time() - conv.clear_requested < 120:
                    n = self.memory.clear()
                    conv.clear_requested = 0
                    return "cleared", f"Done. I've wiped my memory, {n} things. There's a backup if you change your mind.", []
                conv.clear_requested = time.time()
                return "not cleared: ask the user to confirm they want everything erased", "", []
            if name == "set_volume":
                level = a.get("level")
                level = self.volume + int(a.get("change", 0)) if level is None else int(level)
                said, acts = self._set_volume(level, conv)
                return (f"volume {self.volume}" if acts else f"not changed yet, they must say yes first: {said}"), \
                    said or "Muted.", acts
            if name == "wifi":
                return await self._wifi_tool(a, conv)
            if name == "get_settings":
                from .tuning import describe
                info = self.insight() if self.insight else ""
                return f"How you're doing:\n{info}\n\nYour settings:\n{describe(self.settings)}", "", []
            if name == "change_setting":
                from .tuning import change
                if a.get("name") == "volume":  # the same way as set_volume, so the danger zone always asks
                    return await self._run_tool("set_volume", {"level": int(float(a.get("value", self.volume)))},
                                                conv, ctx)
                changed, note = change(self.settings, a.get("name", ""), a.get("value", ""))
                return note, "", []
            if name == "music":
                said = await self._music(a)
                if a.get("action") == "list":
                    return said, "", []
                if quick_failed(said):
                    return said + (" (Maybe it was misheard: call music with action list to see what's there and play "
                                   "the closest match. If nothing's close, say it isn't in the folder.)"), "", []
                return said or "done", said, []
            if name == "switch_voice":
                args = {k: a[k] for k in ("number", "name") if a.get(k)} or {"step": int(a.get("step") or 1)}
                r = self._switch_voice(args)
                return r.text, r.text, []
            if name == "study_progress":
                return await self._study_progress_any(a.get("person", "")), "", []
            if name == "web_search":
                q = a.get("query", "")
                home = self.settings["location_name"] or ""
                if home and re.search(r"\b(near|nearby|local|richmond|kew|twickenham|my area|round here)\b", q, re.I) \
                        and "london" not in q.lower() and "uk" not in q.lower():
                    a["query"] = f"{q} ({home}, UK)"  # their Richmond, not the one in Virginia
                await say_while(ctx, "search")
                with timing.span("search"):
                    found = await self.llm.web_search(a.get("query", ""))
                ctx.setdefault("searched", []).append((a.get("query", ""), found))
                return found, "", []
            if name == "go_online":
                if not self.online:
                    return "going online isn't available", "", []
                task, kind = a.get("task", ""), ""
                for word, (k, how) in PLACES.items():
                    if re.search(word, task, re.I):
                        task, kind = f"{task}\n\n{how}", k
                        break
                want = None
                if kind == "tennis":
                    from .tennis import parse_want
                    want = parse_want(a, self.now().date())  # None: not enough to go on, the helper works it out
                r = self.online.start(task, who=ctx.get("speaker", ""), today=self.now().strftime("%A %d %B %Y"),
                                      home=self.settings["location_name"] or "", kind=kind, tennis=want)
                if r == "started":
                    line = random.choice(["On it.", "Doing that now.", "Okay, I'm on it."])
                    return "started in the background; say only the confirmation", line, []
                return r, "", []
            if name == "notes":
                from .notes import Notes
                nb = Notes(self.settings.data_dir)
                act = a.get("action")
                if act == "save":
                    n = nb.add(a.get("title", ""), a.get("text", ""))
                    return f'saved "{n["title"]}"', f"Saved: {n['title']}.", []
                if act == "delete":
                    k = nb.delete(a.get("query", ""))
                    return f"deleted {k}", (f"Deleted {k} note{'s' if k != 1 else ''}." if k else "I couldn't find that one."), []
                found = nb.find(a.get("query", ""))
                if not found:
                    return "no saved notes match", "", []
                return "\n".join(f"- {n['title']} (saved {n['saved']}): {n['text']}" for n in found[-10:]), "", []
            if name == "cooking":
                if a.get("action") == "stop":
                    conv.cooking = ""
                    return "cooking mode off", "", []
                conv.cooking = a.get("dish", "") or "something"
                return ("cooking mode on: now guide them (see Cooking mode). Start by asking what you need: how many "
                        "people, what they've got, oven or hob.", "", [])
            if name == "timetable":
                from .timetable import Timetable, which_day
                tt = Timetable(self.settings.data_dir)
                if a.get("this_week"):
                    tt.set_this_week(a["this_week"], self.now().date())
                if a.get("subject"):
                    r = self._have_lesson(a["subject"].lower().strip(), a.get("day", "today") or "today")
                    if r:
                        return r.text + " (Say exactly this.)", "", []
                return tt.spoken(which_day(a.get("day", "today"), self.now())) + " (Say exactly this, week letter included.)", "", []
            if name == "save_account":
                if not self.online or not self.online.logins:
                    return "not available", "", []
                label = self.online.logins.save_account(a.get("label", ""), a.get("email", ""), a.get("password", ""))
                return f'saved "{label}"', f"Got it, saved as your {label}.", []
            if name == "school":
                at, ready = self.homework_ready
                fresh = ready and time.strftime("%Y-%m-%d", time.localtime(at)) == self.now().strftime("%Y-%m-%d")
                if a.get("what") == "homework" and fresh and not a.get("check_now"):
                    return (f"You checked Bromcom yourself at {time.strftime('%H:%M', time.localtime(at))} this morning: "
                            f"{ready} Tell them, briefly, only what's due tomorrow ({self.now() + __import__('datetime').timedelta(days=1):%A}) "
                            "or later: never anything due today or before. No need to check again.", "", [])
                if ctx.get("scheduled"):
                    # A scheduled check needs the answer now, not a job that reports back later.
                    if a.get("what") == "homework" and not fresh and self.refresh_homework:
                        if await self.refresh_homework():
                            at, ready = self.homework_ready
                            fresh = bool(ready)
                    if a.get("what") == "homework" and fresh:
                        return (f"Their homework on Bromcom, read at {time.strftime('%H:%M', time.localtime(at))} "
                                f"today: {ready}", "", [])
                    return "couldn't read the school portal just now", "", []
                if not self.online:
                    return "going online isn't available", "", []
                r = self.online.start(self._school_task(a.get("what", "homework"), a.get("detail", "")),
                                      who=ctx.get("speaker", ""), today=self.now().strftime("%A %d %B %Y"),
                                      home=self.settings["location_name"] or "", kind=f"school_{a.get('what', 'other')}")
                if r == "started":
                    return "started: you're checking it now; say only the confirmation", random.choice([
                        "Checking your homework now.", "On it, looking at Bromcom now."]), []
                return r, "", []
            if name == "online_job":
                if not self.online:
                    return "nothing running", "", []
                if a.get("action") == "stop":
                    r = self.online.stop()
                    return r, ("Okay, I've stopped. Nothing final was done." if r.startswith("stopped") else ""), []
                return self.online.status(), "", []
            if name == "think_harder":
                return "already using the larger model", "", []
        except (KeyError, ValueError, TypeError) as e:
            return f"error: {e}", "", []
        return f"error: unknown tool {name}", "", []

    async def _study_progress_any(self, person: str = "") -> str:
        """From Study Buddy online when Buddy is connected to it, else from this Mac."""
        cloud = self.study_cloud() if self.study_cloud else None
        if cloud:
            import httpx
            url, key = cloud
            try:
                async with httpx.AsyncClient(timeout=15) as c:
                    r = await c.get(f"{url.rstrip('/')}/study/api/sync/progress",
                                    params={"name": person or self.settings["user_name"] or ""}, headers={"X-Sync-Key": key})
                if r.status_code == 200:
                    return r.json().get("text", "")
                return f"Study Buddy online didn't answer ({r.status_code})."
            except httpx.HTTPError:
                return "Couldn't reach Study Buddy online right now."
        return self._study_progress(person)

    def _study_progress(self, person: str = "") -> str:
        """A plain summary of someone's revising, for Buddy to talk about."""
        if not self.study:
            return "Study Buddy isn't set up."
        store, practice = self.study
        profiles = store.profiles()
        if not profiles:
            return "Nobody has a Study Buddy profile yet (open Study from Buddy's web page)."
        want = (person or self.settings["user_name"] or "").strip().lower()
        p = (next((x for x in profiles if x["name"].lower() == want), None)
             or next((x for x in profiles if want and x["name"].lower().startswith(want.split()[0])), None)
             or next((x for x in profiles if x["id"] == store.recorder_owner()), None) or profiles[0])
        from .practice import describe_progress
        lessons = [x for x in store.lessons(p["id"]) if x["status"] == "ready"]
        return describe_progress(p["name"], lessons, practice.progress.summary(p["id"]), practice.progress.recent(p["id"]))

    async def _week_weather(self) -> str:
        data = await self.weather.fetch()
        if not data:
            return "weather unavailable"
        d = data["daily"]
        rows = []
        for i, date in enumerate(d["time"]):
            day = DAY_NAMES[datetime.strptime(date, "%Y-%m-%d").weekday()]
            rows.append(f"{day}: {WMO.get(d['weather_code'][i], 'mixed')}, high {round(d['temperature_2m_max'][i])}, "
                        f"low {round(d['temperature_2m_min'][i])}, rain chance {d['precipitation_probability_max'][i]}%")
        return "\n".join(rows)
