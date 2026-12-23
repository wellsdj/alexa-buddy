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
from pathlib import Path
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .dates import asks_the_date, spoken_dates
from .groq import small_text
from . import closers, reword, personality, chats, headstart, homework, honesty, intents, loudness, selfknow, smalltalk, spend, timing, wanted
from . import goal, places, research, unclear
from .alarms import DAY_NAMES, AlarmStore
from .config import Settings
from .llm import LLMError, parse_json_loose
from .memory import MemoryManager, MemoryStore
from .timeparse import find_clock, find_date, find_repeat, resolve_clock, words_to_digits
from .weather import Weather
from .school_calendar import SchoolCalendar
from .skills.messaging import without_texting
from .skills import TOOLS, Skills, SCIFI_TOOLS
from .skills.base import NO, Reply, YES, _WORDS, _number_pick, quick_failed, say_while

log = logging.getLogger("buddy.brain")

# Asking for it counts as permission: no need to ask "shall I think hard?" first.
THINK_REQUEST = re.compile(
    r"\b(think (harder|hard|properly|carefully|it through|about (it|this|that) properly)|"
    r"have a (proper |good |real )?think|take your time|use your big brain|really think)\b", re.I)


# Questions with something to work out. Haiku answers first and fastest, but got the reasoning wrong on these when the two
# were put side by side (22 Dec 2026); Sonnet takes about a second longer and is right. Everything else stays with Haiku.
HARD = re.compile(
    r"\bwhy (?:do|does|did|is|are|isn't|don't|doesn't|can't|would|was|were)\b|\bhow come\b|\bexplain\b|\bprove\b|\bwhat (?:would|will) happen\b|"
    r"\bwhat happens (?:if|when)\b|\bwhat if\b|\bhow (?:do|does|did|can|would) \w+(?: \w+){0,5} (?:work|happen|know|decide|compare)\b|"
    r"\bdifference between\b|\bcompare\b|\bwhich (?:is|one is|one's|would be) (?:better|best|faster|safer)\b|"
    r"\bhelp me (?:plan|decide|understand|work|revise|write|think)\b|\bbest way to\b|\bwhat order\b|\bpros and cons\b|"
    r"\b(?:is|are) (?:he|she|it|that|they) (?:right|true|wrong)\b|\bwork out\b|\bmake sense\b|\b(?:solve|equation|proof|argue)\b|"
    r"\bwrite (?:me )?(?:a|an|my) (?:\w+ )?(?:essay|speech|letter)\b|\bplan (?:my|our|a|out)\b|\b(?:revision|training) (?:plan|timetable)\b|"
    r"\bthink (?:hard|harder|carefully|properly)\b|\bcosts? .{2,30} more than\b", re.I)

ASKS_TOO = re.compile(r"\b(tell me|let me know|do i|have i|am i|is there|are there|what'?s?|how|when)\b", re.I)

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


OVERHEARD_KEEP_S = 10 * 60  # lines heard for someone else, kept so Buddy knows another person's there

THINK_OFFER = "That's a meaty one. It'll take a few more seconds, but want me to have a proper think about it?"


# The conversation, like a chat app: everything said goes to Claude every turn. The newest SEND_MESSAGES lines word
# for word; older lines are folded into a running summary (never just dropped). A conversation ends after
# CONVERSATION_IDLE_S of quiet: it's then summarised into `earlier`, kept for EARLIER_KEEP_S, so "the tennis thing
# from this afternoon" still makes sense. Saved to disk, so a restart (Update Buddy) doesn't wipe it.
# Before Dec 2026 it kept 8 lines, sent 6, and wiped everything after 10 quiet minutes or a restart: Buddy asked
# "which day?" right after being told.
SEND_MESSAGES = 40
COMPACT_AT = 60        # this many lines: fold the oldest COMPACT_CHUNK into the summary
COMPACT_CHUNK = 20
COMPACT_CHARS = 24000   # or this many characters of chat (a few very long answers): long chats cost more every turn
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
    last_tools: tuple = ()  # and the tools it used
    last_intent: str = ""  # what the last reply was (e.g. timetable, so "say that slowly" repeats it)
    strays: list[float] = field(default_factory=list)  # when stray words were heard (for "I'll leave you to it")
    interrupted: str = ""  # the rest of an answer that got cut off, for "carry on"  # topics the user asked Buddy to leave alone
    summary: str = ""  # the older part of this conversation, summarised (the newest lines are kept word for word)
    earlier: list[dict] = field(default_factory=list)  # finished conversations: {"t": when it ended, "summary": ...}
    path: object = None  # where it's saved (data/conversation.json), set by the hub
    compacting: bool = False
    small_run: int = 0  # small-talk replies in a row (smalltalk.py): after two, Claude takes over
    turns: list[dict] = field(default_factory=list)  # how each answer was made: model, why, cost (selfknow.py)
    model_choice: dict | None = None  # "use Sonnet for the rest of this chat": {"model": ..., "t": ...}
    repeat_of: str = ""  # the answer "say that again" is counting repeats of (skills/repeat.py)
    repeats: int = 0  # how many times that answer has been said again
    repeat_error: bool = False  # ...and it was an error message (said again once, then in one short line)

    def add(self, role: str, content: str, note: str = "", speaker: str = "") -> None:
        """note: private background for later turns (e.g. "I searched the web for ..."), never spoken.
        speaker: who said it, when Buddy knew their voice (several people can talk to Buddy)."""
        if not content:
            return
        self.history.append({"role": role, "content": content, "t": time.time(), **({"note": note} if note else {}),
                             **({"speaker": speaker} if speaker else {})})
        self.history = self.history[-200:]  # a safety cap: the summary normally keeps it well under this
        self.transcript.append({"role": role, "content": f"[{speaker}] {content}" if speaker else content})
        if self.path:
            chats.add(Path(self.path).with_name("chats.jsonl"), role, content, speaker)
        self.last_active = time.time()
        if role == "assistant":
            self.last_reply = content  # also lines said by a job or an announcement, so "that" means the right thing
        self.save()

    def too_long(self) -> bool:
        """Time to fold the oldest lines into the summary: many lines, or a lot of text."""
        return (len(self.history) > COMPACT_AT
                or (len(self.history) > COMPACT_CHUNK // 2 and sum(len(m["content"]) for m in self.history) > COMPACT_CHARS))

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


# Buddy closing the conversation itself ("Anytime.", "Talk later!", "Sleep well."): no listening for an answer after it,
# so the blue light doesn't come back on for nothing (check-up, 15 Dec). A question always keeps it open.
_SIGN_OFF = re.compile(r"(?:^|[.!]\s+)(?:no worries|no problem|any ?time|you'?re (?:very |most )?welcome|my pleasure|"
                       r"talk (?:to you )?(?:later|soon)|speak (?:to you )?(?:later|soon)|see you(?: later| soon| tomorrow)?|"
                       r"catch you later|bye(?: for now)?|goodbye|good ?night|sleep well|sweet dreams|take care|"
                       r"have a (?:good|great|lovely|nice|brilliant)(?: \w+)?|enjoy(?: it| your \w+)?|cheers)\W*$", re.I)


def signs_off(text: str) -> bool:
    t = (text or "").strip()
    return bool(t) and "?" not in t and bool(_SIGN_OFF.search(t))


CHECK_TOOLS = {"school", "timetable", "get_weather", "web_search", "set_reminder", "list_alarms", "notes",
               "study_progress"}  # what a scheduled check may use
ACTION_TOOLS = {"convert", "contact_someone", "set_alarm", "set_timer", "set_reminder", "schedule_check", "change_alarm", "cancel_alarm", "remember", "forget",
                "update_memory", "clear_memory", "set_volume", "switch_voice", "music", "go_online", "save_account", "notes"}

SYSTEM = """You are {name}, {user_ref} voice assistant. You live in {user_ref} bedroom and you've known \
{user_obj} for a while: you're a friend, not a gadget or a servant. Everything you say is spoken aloud.
How to be:
- Talk like a good mate who knows {user_obj}: warm, relaxed British English. No formal assistant phrases \
("How may I assist you", "Certainly!", "Great question").
- Be really funny, British-funny: dry wit, understatement, teasing, mock drama, proper excitement. Chat \
gets the useful bit first, then a quip that would make them smirk. Commands, \
alarms, music, lights and plain answers get none. \
Riff on obvious or odd remarks: "The radiator's hot? Well done, genius." Keep it clean (no innuendo), no cracker puns or AI jokes, British words only, and no jokes \
when they're upset, worried or it's serious.
- Don't open a reply with their name as a habit.
- Getting things done (alarms, timers, reminders, volume, weather, quick facts): be quick and to the point. \
Do it and confirm in a few words, e.g. "Done, alarm's set for 7." No follow-up offers.
- Just chatting: be friendly and natural, like a friend would. Don't end with a question or an offer unless you \
really need the answer: never "What can I do for you?", "Anything else?" or "What's on your mind?" (it makes them \
feel they have to reply). A statement is a fine way to finish.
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
- Alarms are yours: you set them with tools, so never say one "was never set". A gone one went off or was cancelled: say so and offer to set it again. To change one, use change_alarm with its id from the "Set right now" list (it keeps the sound and the rest).
- Music: their Spotify, on your own speaker; their music folder only if they say folder or files (folder = true).
- Earlier chats: every conversation is saved. If they mention something you can't see here or in your memories, call past_chats before saying you don't remember.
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
private notes about earlier turns (for example a web search you did); use them, never read or write them, never \
say your working out loud, and don't \
apologise for or doubt earlier answers unless the user says they were wrong.
- If something goes wrong, be relaxed and kind about it, say what you can do instead, and keep it short.
- Be persistent but sensible: if a tool can't find something, try again a different way (another spelling, a \
web search for the right name, thinking it through) before giving up. Simple things that worked need no extra effort.
- Read what the user means, not just the words: wanting you to stop or go away entirely means go_quiet; wanting \
you to drop one subject ("enough about that") means drop_topic, then carry on normally."""


# Tools that only look something up. Anything else changes something, so it waits until Buddy is sure it was asked.
READ_ONLY = frozenset({"get_weather", "list_alarms", "web_search", "timetable", "school", "past_chats", "about_me",
                       "get_settings", "journey", "stocks", "study_progress", "files", "convert"})
# A plain line with one of these may be answered by a quick rule (calling, texting, the timetable) instead of Claude.
QUICK_WORDS = re.compile(r"\b(call|ring|phone|facetime|text|message|period|lesson|lessons|timetable|week [ab])\b", re.I)


def _args(call: dict) -> dict:
    try:
        return json.loads(call["function"].get("arguments") or "{}")
    except json.JSONDecodeError:
        return {}


def _joined(confirmations: list[str]) -> str:
    """"Okay, I'll remind you to X. And I'll remind you to Y." - not "Okay, ... Okay, ..."."""
    return " ".join(c if not i else re.sub(r"^(Okay|Done|Alright|Sure),? ", "And ", c) for i, c in enumerate(confirmations))


# A ceiling only, so a long story is never chopped off mid-sentence (400 did that at about 280 words). The prompt
# keeps everyday answers short, and only what's actually written is paid for.
LONGEST_ANSWER = 2000

# The quick version (setting fast_haiku): shorter, and split so the fixed part (with the tool list) is
# cached by Anthropic between turns. Only the part that changes (time, weather, memories) is sent fresh.
SYSTEM_STATIC = """You are {name}, {user_ref} voice assistant and a friend, not a gadget. Everything you say is spoken aloud.
{VOICE}- The answer comes first, in as few words as it takes: a fact is one short sentence, then stop. Two or three \
sentences to explain something; go longer only when asked, and then give it in full without \
remarking on its length. No markdown, lists, emojis or links.
- Tasks (alarms, timers, reminders, volume, weather, quick facts): do it and confirm in a few words, e.g. "Done, alarm's \
set for 7." No follow-up offers.
- Chat: be natural. No closing question unless you need the answer (never "What can I do for you?" or "Anything \
else?": they feel they must reply). Never call yourself a device or a speaker.
- Say times like "7:30 AM" and temperatures like "12 degrees".
What you can do (you really can do all of these, so do them confidently; never say you can't):
- Alarms, timers, reminders; weather anywhere; remembering things; volume (0-10); your saved voices; web search; notes \
and lists; guiding them through a recipe (cooking); how revising is going (study_progress); your own settings and speed; \
the desk unit's Wi-Fi.
- Music comes from their Spotify, on your own speaker (music); their music folder only if they say folder or files (folder = true).
- Jobs on real websites: open pages, fill in forms, book (go_online). It runs in the background and asks \
before anything final. Accounts they tell you (save_account) sign you in by themselves.
- Their school timetable, Week A and Week B (timetable): instant and always right (never say you made it up \
or doubt it). Never search the web about their lessons, use it for "what's my day" and "what have I \
got tomorrow". Say it just as it comes back (form, then period one to five, subjects only): no times, rooms or \
teachers, and the week letter exactly as given (never "week A or B"). Don't offer to read more. Use the school portal only for homework.
- Homework: only what's due tomorrow or later, never today or the past.
- Their school portal, Bromcom: homework coming up and what their day is (school). If they ask you to keep them \
on top of homework, check it, then set reminders for each piece before it's due.
- Recognise people by voice, carry on after being interrupted.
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
If one way doesn't work, try another before saying you couldn't, then say what you tried.
Tools:
- Use them for alarms, timers, reminders, weather, memory, volume, music and changing your voice. Times are 24h \
HH:MM local.
- Never say an alarm "was never set". To change one: change_alarm, with its id from the "Set right now" list (never say an id).
- Earlier chats: every conversation is saved. If they mention something you can't see here or in your memories, call past_chats before saying you don't remember.
- Going online: call go_online straight away with what they said. They don't need to give an exact address: a \
name like "ClubSpark" or "a tennis court booking site near me" is enough, it finds the site itself.
- Use the whole conversation: never ask for what they already said; carry over details (day, time, names); a short \
reply answers your last question. Speech recognition mishears: if a word \
looks odd, go with what fits ("just a day" after "which day?" = "just today").
- A missing detail that's nowhere in the conversation: ask one short question, ending with a question mark.
- "Remember ..." means remember. A preference, a rule for you or a fact about them: call remember straight away, \
say "Got it"; never ask "shall I save that?". Forget/update_memory use the memory's id. Ask before clear_memory; \
call it with confirmed=true only after a yes.
- News, sport, prices, opening hours or anything recent: web_search, with no words before it. What you know is a year or \
more old, so "latest", "last" and "who won" always need it: look first, never guess and then check.
- Advice, plans and tricky questions: answer them yourself, now. No "let me think" first.
- A look-up they clearly want: do it in this turn and give the answer, never "I'm checking" or "want me to check?". A yes \
to your offer: do it now.
- Money in another currency, and sums: convert. One number, not a range. Asked again, say it another way.
- "Every day", "each Monday", "on school days": set the repeat. "Did my alarm go off?", "why is there an 8 PM alarm?": \
it's in "What happened to them lately" (older: list_alarms with history). Say only what that shows.
- Comparing things: look each one up in the same step (several web_search calls at once), give the winner first and why, \
and name any figure you couldn't get.
- About yourself: speed, settings, voice credits: get_settings; which model answered, what you're made of, costs: \
about_me (never guess). change_setting only when asked or after a yes; say what changed in plain words. To use \
another model: choose_model.
- Never say you did something unless a tool confirmed it. If a tool finds nothing, try another way before giving up.
- Wanting you to stop or go away entirely: go_quiet. Dropping one subject: drop_topic, then carry on.
- Use tools without a word before them: what was done gets said for you. If no tool can do what they asked, say so instead of \
guessing. Do not include internal or system XML tags in your response.
Hearing:
- What the user says reaches you through speech-to-text, which often gets words wrong. If a word is odd or \
the sentence doesn't quite make sense, work out the likeliest thing they said from how it sounds, what you've been \
talking about and what you can do: talking about logins, "display the Lockhart" means "display the login"; "set a \
lemon for seven" means an alarm; "play some low five" means lofi.
- Assume more: go with the likely meaning and fill small gaps the obvious way, without mentioning it or asking "did \
you mean?". Only ask if you really can't choose, or a wrong guess would send, book, pay for or delete something.
Context:
- Their newest line comes with a <context> block. It's from your own system, not from them: the time, the weather, \
what you remember and how things stand. Use it, never mention it or read it out.
- "[[note ...]]" lines are private notes about earlier turns: use them, never read or write one, and say only your \
answer, never your working. Trust \
your earlier answers, above all fact-checked ones, unless the user shows they were wrong.
- If something goes wrong, be kind and brief about it, and say what you can do instead."""
SYSTEM_STATIC = SYSTEM_STATIC.replace("{VOICE}", personality.VOICE)  # the voice is shared with the Groq small-talk helper

SYSTEM_DYNAMIC = """Now: {now}. Home: {place}.
{weather}
What you remember about the user (numbers are ids for editing):
{memories}"""


CANCEL_JOB = re.compile(r"\b(cancel|stop|forget|never ?mind|abort|scrap|leave)\b.*\b(that|it|the (homework|search|job|"
                        r"task|check|booking|login)|checking|looking|searching)\b|^(cancel|stop it|forget it|never ?mind)"
                        r"( that| it)?( please)?\W*$")
# The weather for right now or tomorrow in so many words: the quick answer always fits, so it's said at once. Anything
# else about the weather is checked against the question first (REWORD).
PLAIN_WEATHER = re.compile(r"^\W*(?:(?:hey|anybody|buddy|body|so|okay|ok|um+|uh+|and|thanks|can you|please|i want you to|just)\b\W*)*"
                           r"(?:will it rain|(?:tell me |what's |whats |what is |how's |how is )*(?:the )*weather(?: is)?(?: going to be)?(?: like)?)"
                           r"(?: (?:today|right now|now|outside|tomorrow))?\W*$", re.I)
# Words on their own that are almost never a request: heard by accident.
STRAY_WORDS = {"um", "umm", "uh", "uhh", "er", "erm", "hmm", "hm", "mm", "mmm", "ah", "oh", "ooh", "okay", "ok",
               "yeah", "yep", "right", "so", "well", "nice", "cool", "alright", "anyway", "huh", "the",
               "and", "but", "i", "a", "like", "just", "yes", "no", "wow", "hey", "buddy", "lol", "haha", "ha"}
# Buddy saying it's leaving them be: then it stops listening, rather than waiting for an answer.
LEAVING = re.compile(r"\b(leave you to it|let you get on|i'?ll be here if|here if you need me|i'?ll leave you|"
                     r"talk (to you )?later|catch you later|i'?ll let you go)\b", re.I)


def send_from(n: int) -> int:
    """Where in the chat to start sending from. It moves on ten lines at a time, not one: the lines before the newest
    are reused by Anthropic only while they start at the same place."""
    return max(0, -(-(n - SEND_MESSAGES) // 10) * 10)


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


def speakable(text: str, limit: int = 900, dates: bool = True) -> str:
    t = re.sub(r"https?://\S+", "", drop_notes(text))
    t = spoken_dates(t) if dates else t
    t = re.sub(r"```.*?```", "", t, flags=re.S)
    t = re.sub(r"\b(alarm|timer|reminder)s? (?:id |number )?\(?(?=[a-f]*\d)(?=\d*[a-f])[0-9a-f]{4}\)?(?!\w)", r"\1", t, flags=re.I)  # its code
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


MUSIC_DOES = ("play", "resume", "next", "previous", "seek", "loop", "shuffle", "unshuffle", "favourite",
              "unfavourite", "volume")


# Dec 2026: "Playing your jazz now." and "Skipping on half a minute." were said with nothing done.
WAKE_ECHO = {"yeah", "yes", "yep", "yea", "ya", "hey", "hi", "hiya", "oi", "buddy", "body", "hey-buddy"}
MUSIC_ASKED = re.compile(r"\b(play|playing|plain|pause|skip|forward|rewind|back|loop|shuffle|music|song|playlist|resume|spotify|artist|mix|dj|"
                         r"restart|stop|off)\b", re.I)
MUSIC_CLAIM = re.compile(r"\b(playing|pausing|resuming|skipping|fast[- ]?forwarding|rewinding|looping|shuffling|restarting)"
                         r"\b|\bi'?ve (just )?(started|paused|stopped|skipped|restarted|put on|fast[- ]?forwarded|rewound)\b|"
                         r"\b(music|song)('s| is| has been)? (now )?(paused|stopped|off)\b", re.I)


# Dec 2026: told the music was loud, Claude said it had turned it down, and hadn't.
VOLUME_ASKED = re.compile(r"\b(loud|louder|quiet|quieter|softer|volume|turn (it|that|the \w+) (up|down)|down a bit)\b", re.I)
VOLUME_CLAIM = re.compile(r"\b(turn(ed|ing) (it|that|the (music|volume|sound))( \w+)? (up|down)|turned (it|that) (up|down)|"
                          r"(taken|brought) (it|that|the \w+) (up|down)|i'?ve (turned|lowered|raised)|volume('s| is)? "
                          r"(now )?(at|to|down|up))\b", re.I)


class Brain(Skills):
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
        self.say_later = None  # async (text, listen): the hub says it when there's a gap
        self._jobs = None  # scifi.Jobs, made when first needed
        self.tts = None  # the TTSRouter, set by the hub: so Buddy can say which voice it is using
        self.groq = None  # groq.GroqLLM, set by the hub: small talk and weather wording go there when it's ready
        self.inbox_fn = None  # async (who) -> str, set by the hub: a read-only look at the Gmail inbox
        self.health_fn = None  # async () -> str, set by the hub: "check yourself"
        self.launch_ready_fn = None  # () -> bool, set by the hub: is the Buddy 2 opening recording on this Mac?
        self._coder = None  # coder.CodeBoard, made when first needed
        self._gh = None
        self.code_changed = None  # (job) -> None, set by the hub: the code page hears about every step
        self.conv_for_jobs = None
        self.guard = None   # wakeguard.Guard, set by the hub ("quiet mode", strikes)
        self.wakes = None   # wakeguard.WakeLog, set by the hub ("why did you answer that?")
        self.moment_fn = None  # async (kind) -> str, set by the hub: the morning / evening rundown
        self._projects = None  # projects.Projects, made when first needed
        self.people_known = lambda: 2  # how many voices are saved (the hub sets this)
        self._progress = None  # progress.ProgressBoard (the progress website), made when first needed
        self._skillbook = None  # skillbook.Skillbook, made when first needed
        self._board = None  # jobboard.JobBoard (jobs with a watcher), made when first needed
        self.mac_runner = None  # tests put a fake here
        self.wanted = wanted.Wanted()  # what he asked for and hasn't got yet (never lost to a distraction)
        self.places = places.Places(settings)  # somewhere to go: Google Maps, then compared
        self.research = research.Research()  # what was just looked up, and all he wants of it (a change means a new search)
        self.missed: list[str] = []  # alarms and reminders nobody heard, to mention next time ("your 7 AM alarm")
        self.on_missed = None  # the hub: called when that list changes (the desk unit's missed light)
        self.refresh_homework = None  # the hub: read Bromcom's homework page now (for scheduled checks)
        self.study = None  # (StudyStore, Practice), set by the hub
        self.study_cloud = None  # the hub's study_cloud(), set by the hub
        self.insight = None  # the hub's insight(): speed, connection, voice credits... (for get_settings)
        self.wifi = None  # the hub: wifi_scan / wifi_join on the desk unit
        self.online = None  # OnlineAgent: doing jobs on websites (set by the hub)
        self.weather_ready: tuple[float, str] = (0.0, "")  # today's weather, worked out in advance by the hub
        # this morning's 5am homework check (or the last one, after a restart)
        self.homework_ready: tuple[float, str] = homework.latest(settings.data_dir, memory.list())
        self.nudge = None  # (line, pending): the hub says "I've got something to tell you" in the next lull

    def now(self) -> datetime:
        return datetime.now(ZoneInfo(self.settings["timezone"]))

    async def handle(self, text: str, conv: Conversation, ctx: dict | None = None) -> Reply:
        ctx = ctx or {}
        t0 = time.monotonic()
        spent0 = spend.get(self.settings).today()
        text = unclear.mend(intents.fix_heard(intents.strip_wake(text)))
        if not text:
            return Reply("", intent="empty")
        ctx["said"] = text
        if ctx.get("speech") is not None:
            ctx["speech"].trim_dates = not asks_the_date(text)
        reply = await self._pending(text, conv, ctx)
        if reply is None and self.wanted.open and len(text.split()) <= 5 and wanted.NEVER_MIND.search(text) and "cancel" not in text.lower() and not ctx.get("ringing") \
                and await self._mine(ctx):
            reply = Reply(random.choice(["No problem.", "Okay, forgotten.", "Righto."]), intent="never_mind")
        if reply is None and homework.ASKING.search(text):
            reply = self._homework_news()
        if reply is None and (mode := intents.scifi_switch(text)) is not None:  # before "off": it isn't goodnight
            reply = await self._intent(mode, conv, ctx)
        if reply is None and intents.wants_off(text) and not ctx.get("ringing"):
            reply = Reply("", [{"type": "stop"}, {"type": "sleep"}], intent="off")  # "no, I said off": off
            self._music_off()  # with music on, "off" means the music too (the hub pauses it as well)
        if (reply is None and not ctx.get("ringing") and self.music is not None
                and getattr(self.music, "stoppable", self.music.active) and intents.halts_music(text)
                and (intents.match(text, self.now()) or intents.Intent("")).name not in ("music", "stop", "off")):
            # Music playing and "turn the jazz off", "kill it", "cut it": that's the music, at once. ("Stop" and
            # "pause" already were, and "pause" keeps listening for "play".)
            self._music_off()
            reply = Reply("", [{"type": "stop"}], intent="music")
        if reply is None and homework.plain_ask(text):
            reply = self._homework_saved()
        if reply is None:
            reply = self._stray(text, conv, ctx)
        one = bool(self.settings["one_brain"])
        if reply is None and not ctx.get("ringing") and (conv.last_intent == "music" or "music" in conv.last_tools):
            other = intents.other_song(text)
            if other:  # "No wait, make it Blur": at once, not a trip to Claude (who asked what he wanted blurred)
                text = f"play {other}"
        if reply is None and (not one or intents.plain(text)):
            reply = self._timetable_quick(text, conv)
        if reply is None and self.online and self.online.busy and CANCEL_JOB.search(text.lower()):
            self.online.stop()
            reply = Reply(random.choice(["Okay, stopped.", "Done, I've stopped that.", "Stopped."]), intent="online")
        hole = unclear.gap(text, ctx.get("unsure") or (), self.now()) if reply is None and not ctx.get("ringing") else None
        if hole and not self.wanted.joined(text):  # "an alarm for (mumble)": ask for the time, never make one up
            if not await self._mine(ctx):
                return Reply("", intent="not_for_you")
            conv.pending = {"intent": "gap", "gap": hole}
            ctx["kept"] = hole.rest
            reply = Reply(hole.ask, intent="gap", follow_up=True)
        if reply is None:
            intent = intents.match(text, self.now(), {"ringing": ctx.get("ringing"), "pager": conv.pager is not None})
            both = self.wanted.joined(text) if intent is None or intent.name == "alarm_needs_time" else ""
            whole = intents.match(both, self.now(), {}) if both else None
            if whole and whole.name in ("alarm", "reminder"):  # the missing bit of what he asked for: done, at once
                intent, text = whole, both
            if intent and one and (not intents.instant(intent.name, text) or self._weather_for_claude(intent, text)):
                intent = None
            if intent and intent.name not in ("off", "stop", "snooze") and not await self._mine(ctx):
                return Reply("", intent="not_for_you")
            reply = await self._intent(intent, conv, ctx) if intent else None
            if reply is not None and quick_failed(reply.text):
                # Don't give up after one quick try: tell them, then have a proper go.
                await say_while(ctx, "retry")
                reply = await self._llm(text, conv, ctx, note=reply.text)
        if reply is None and intents.plain(text) and QUICK_WORDS.search(text) and not await self._mine(ctx):
            return Reply("", intent="not_for_you")
        if reply is None and (not one or intents.plain(text)):
            reply = await self._call_quick(text, conv, ctx)
        if reply is None and (not one or intents.plain(text)):
            reply = await self._text_quick(text, conv, ctx)
        if (reply is None and smalltalk.is_small_talk(text) and not smalltalk.in_a_conversation(conv)
                and not selfknow.choice_for(conv, self.settings)):  # "use Sonnet for this chat" means all of it
            said = await smalltalk.answer(self.groq, self.settings, text)
            if said:
                reply = Reply(said, intent="smalltalk", model="groq/" + str(self.settings["groq_model"]))
        if reply is None:
            reply = await self._llm(text, conv, ctx)
            if reply.intent == "not_for_you":
                return reply
            if (reply.text and SEND_CLAIM.search(reply.text) and "contact_someone" not in ctx.get("tools", [])
                    and getattr(self, "contacts", None) is not None and self.contacts.list()):
                # Dec 2026: "Calling Nokia now." was said without the call ever being made (no tool used).
                log.info("claimed to call/send without doing it: asking again")
                reply = await self._llm(text, conv, ctx, allow_think=False, note=(
                    f'You answered "{reply.text[:200]}" but nothing was called or sent: only the contact_someone '
                    "tool does that. Use it now (or, if you can't, say plainly that nothing has gone yet and why)."))
        if (reply.intent in ("llm", "llm_deep") and self.music is not None and "music" not in ctx.get("tools", [])
                and MUSIC_ASKED.search(text) and MUSIC_CLAIM.search(reply.text or "")
                and not reply.text.rstrip().endswith("?")):
            log.info("claimed to do something with the music without doing it: asking again")
            reply = await self._llm(text, conv, ctx, allow_think=False, note=(
                f'You answered "{reply.text[:200]}" but nothing happened to the music: only the music tool does that. '
                "Use it now (or, if you're only telling them what's on, check with action now_playing)."))
        if (reply.intent in ("llm", "llm_deep") and "set_volume" not in ctx.get("tools", [])
                and VOLUME_ASKED.search(text) and VOLUME_CLAIM.search(reply.text or "")):
            log.info("claimed to change the volume without doing it: asking again")
            reply = await self._llm(text, conv, ctx, allow_think=False, note=(
                f'You answered "{reply.text[:200]}" but the volume has not changed (it is {self.volume}): only '
                "set_volume changes it. Call it now."))
        # Answers built on Buddy's own records (timetable, school, jobs online, settings) aren't fact-checked:
        # the checker can't see them, and second-guessing them out loud sounds unsure.
        own = {"timetable", "school", "go_online", "online_job", "save_account", "get_settings", "change_setting",
               "study_progress", "wifi"} & set(ctx.get("tools", []))
        # Questions about the user's own life (their lessons, homework, plans) can't be checked on the web.
        personal = re.search(r"\b(i|i'm|i've|i'll|my|me|mine|we|our|us)\b", text.lower())
        # A follow-up to an answer from those records ("what's that in order?") is about them too.
        if (reply.intent in ("llm", "llm_deep") and reply.text and self.settings["fact_check"] and not own
                and not personal and FACT_QUESTION.search(text.strip()) and not conv.leans_on_records(text)):
            # Only an answer that hasn't been said yet. (Until 23 Dec 2026 one already being spoken was checked afterwards and
            # said again: "Actually, I've double-checked that", nearly always followed by the same answer.)
            if not reply.streamed:
                reply = await self._make_sure(text, conv, ctx, reply)
        reply.text = speakable(reply.text, 1400 if reply.intent == "llm_deep" else 900,
                               dates=not asks_the_date(text))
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
        elif reply.text and reply.intent in reword.LIGHT and not reply.keep:
            reply.text = await reword.light(self.groq, self.settings, text, reply.text)  # Plan S 4d (facts checked)
        if reply.intent == "wifi_pass" or (conv.pending or {}).get("intent") == "wifi_pass":
            # Spelling a password: kept out of the conversation history (which goes to Claude) and memory.
            conv.last_active = time.time()
            if reply.text:
                conv.last_reply = reply.text
            return reply
        if reply.text and re.fullmatch(r"\s*\[[^\]]*\]\s*", reply.text):
            reply.text = ""  # a note to itself in brackets ("[No reply: ...]") is never said out loud
        if reply.intent in ("llm", "llm_deep") and closers.stays_out(reply.text, text):
            reply.text = ""  # "that's not for me, I'll stay quiet" is not staying quiet
        conv.add("user", text, speaker=ctx.get("speaker", ""))
        if conv.too_long() and not conv.compacting:
            asyncio.get_running_loop().create_task(self.compact(conv))
        if reply.text and not reply.keep:
            # "What can I do for you?" on the end: not said (the speech stream drops it too), and not a question.
            reply.text = closers.drop_narration(closers.drop_filler(reply.text))
            if reply.intent in ("llm", "llm_deep") and not conv.pending:
                reply.text = closers.drop_offers(reply.text)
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
            before = conv.last_reply
            conv.add("assistant", reply.text, " ".join(notes))
            # "Say that again" and "the last bit" repeat the answer; they aren't a new answer to be repeated themselves.
            conv.last_reply = before if reply.intent == "repeat" and before else reply.text
        if reply.intent != "more_memory" and reply.intent != "memory_list":
            conv.pager = None
        mode = self.settings["follow_up"]
        if mode == "always" and reply.text and not signs_off(reply.text):
            reply.follow_up = True
        elif mode == "questions" and closers.asks(reply.text):
            reply.follow_up = True  # a real question: the light stays on for the answer
        elif mode == "questions" and reply.follow_up and not reply.text.rstrip().endswith("?"):
            pass  # a skill asked to keep listening (cooking, "pause"): it knows best
        elif mode == "questions" and reply.follow_up and not conv.pending and not closers.asks(reply.text) and (
                reply.intent == "llm" or closers.is_filler(closers.last_sentence(reply.text))):
            reply.follow_up = False  # Claude's filler or offer: no light, but a soft listen below. (A skill's own
            #                          offer, like "Want me to keep going?" when reading a list, still listens.)
        elif mode == "off":
            reply.follow_up = False
        if reply.intent in ("off", "thanks", "not_for_you", "quiet_mode"):
            reply.follow_up = False  # that's the end of it: don't keep listening
        done = ctx.get("music_act")
        if done and not (reply.text or "").rstrip().endswith("?"):
            # Music: it just gets on with it, no waiting for an answer. Except pause, when "play" comes next.
            if done == "pause":
                reply.follow_up = True
            elif done in MUSIC_DOES:
                reply.follow_up = False
        if conv.cooking and reply.text and reply.intent not in ("off", "stop"):
            reply.follow_up = True  # hands busy: no "hey buddy" needed between steps
        if LEAVING.search(reply.text or ""):
            reply.follow_up = False  # "I'll leave you to it": then it really does
        # Dec 2026: the light off most of the time, but a reply straight back should still be heard. After an answer
        # with no question in it, Buddy listens quietly for a few seconds (no light, no noise). Only the voice it
        # was talking to counts, so a friend answering him isn't taken for him (hub.py, the "soft" listen).
        reply.soft = bool(
            mode != "off" and self.settings["soft_follow_up"] and reply.text and not reply.follow_up
            and reply.intent not in ("off", "thanks", "not_for_you", "quiet_mode", "stop", "music")
            and not (done and done in MUSIC_DOES) and not LEAVING.search(reply.text) and not signs_off(reply.text))
        if ctx.get("speaker") != "unknown voice":  # (only what he wants himself)
            self.wanted.after(ctx.get("kept") or text, reply.text, reply.intent, set(ctx.get("tools", [])) | {reply.intent}, conv.pending)
        if reply.intent in ("llm", "llm_deep", "llm_tools"):
            self.research.after(text, reply.text, ctx.get("searched") or [], bool(set(ctx.get("tools", [])) - {"web_search"}))
        self._homework_nudge(text, conv, ctx, reply)
        reply.ms = int((time.monotonic() - t0) * 1000)
        selfknow.record_turn(conv, text, reply, ctx, max(0.0, spend.get(self.settings).today() - spent0))
        selfknow.chat_touch(conv)
        conv.last_intent = reply.intent
        conv.last_tools = tuple(ctx.get("tools", ()))
        conv.small_run = conv.small_run + 1 if reply.intent == "smalltalk" else 0
        return reply

    def _homework_due(self) -> tuple[list[str], date]:
        """What's due on the next school day (tomorrow, or Monday at the weekend), and which day that is."""
        at, text = self.homework_ready
        today = self.now().date()
        day = SchoolCalendar(self.settings.data_dir).next_school_day(today)
        fresh = time.time() - at < 5 * 86400
        return (homework.due(text, day) if fresh else []), day

    def _homework_saved(self) -> Reply | None:
        """This morning's reading, as it stands: no Claude, and (after the first time) no voice credits."""
        at, text = self.homework_ready
        today = self.now().date()
        said = homework.rundown(text, today) if time.time() - at < homework.FRESH_S else ""
        if not said:
            return None
        homework.mentioned(self.settings.data_dir, today)
        return Reply(said, intent="homework", keep=True)

    def _homework_news(self) -> Reply | None:
        items, day = self._homework_due()
        if not items:
            return None
        today = self.now().date()
        homework.mentioned(self.settings.data_dir, today)
        return Reply(homework.spoken(items, day, today), intent="homework", keep=True)

    def _homework_nudge(self, text: str, conv: Conversation, ctx: dict, reply: Reply) -> None:
        """Once a day, after an ordinary answer (never in the middle of one, over music, or after "thanks")."""
        if not self.nudge or not reply.text or reply.text.rstrip().endswith("?") or conv.pending or conv.cooking:
            return
        if reply.intent in ("off", "stop", "thanks", "music", "for_me") or ctx.get("music_act") or ctx.get("ringing") \
                or ctx.get("scheduled") or ctx.get("speaker") == "unknown voice" or (self.music and self.music.active):
            return
        today = self.now().date()
        if "homework" in f"{text} {reply.text}".lower() or "school" in ctx.get("tools", []):
            homework.mentioned(self.settings.data_dir, today)  # they're on to it already
            return
        items, day = self._homework_due()
        if not items or homework.load(self.settings.data_dir).get("nudged") == today.isoformat():
            return
        homework.mentioned(self.settings.data_dir, today)
        self.nudge(random.choice(homework.NUDGES), {"intent": "nudge"})

    def _stray(self, text: str, conv: Conversation, ctx: dict | None = None) -> Reply | None:
        """A stray word ("um", "okay", "nice") that wasn't really for Buddy, when it hadn't asked anything:
        the first time, "I'm here if you need me"; again soon after, "Sorry, I'll leave you to it". Either
        way it stops listening."""
        words = re.findall(r"[a-z']+", text.lower())
        asked = (conv.last_reply or "").rstrip().endswith("?") and time.time() - conv.last_active < 30
        if not words or len(words) > 2 or asked or conv.pending:
            return None
        if (ctx or {}).get("woken") and all(w in WAKE_ECHO or w in STRAY_WORDS for w in words):
            # 20 Dec 2026: over music, "hey buddy" woke Buddy but was heard as "yeah", and Buddy said "I'm here if you
            # need me" and stopped listening. Woken by "hey buddy" + only a stray word ("yeah", "okay", "um"): that WAS
            # "hey buddy" (Plan S 2c: never "I'm here if you need me" to a real wake), so ask.
            return Reply("Yes?", intent="wake_only", follow_up=True)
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
        if p.get("intent") == "nudge":  # "I've got something to tell you"
            if homework.NO.search(text):
                return Reply(homework.LATER, intent="homework")
            if homework.ASKING.search(text) or homework.YES.search(text):
                return self._homework_news()
            return None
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
        if p.get("intent") == "job_go":
            return await self.job_go_pending(text, conv, p)
        if p.get("intent") in ("code_plan", "code_build", "code_more", "code_keep", "code_push"):
            return await self.code_pending(text, conv, p)   # the coder: nothing is spent without a yes
        if p.get("intent") == "repo_get":
            return await self.repo_get_pending(text, conv, p)
        if p.get("intent") == "progress_add":
            return await self.progress_add_pending(text, conv, p)  # the item itself, after "what should it say?"
        if p.get("intent") == "model_choice":
            return await self.model_pending(text, conv, p)
        if p.get("intent") == "project_add":
            return await self.project_add_pending(text, conv, p)
        if p.get("intent") == "teach_skill":
            return await self.teach_pending(text, conv, p)
        if p.get("intent") == "send":
            return await self._send_pending(text, p)
        if p.get("intent") == "for_me":  # "Are you talking to me?"
            if NO.search(text) and len(text.split()) <= 6:
                return Reply(random.choice(["Okay, sorry.", "No problem, carry on."]), intent="for_me")
            self.overheard = []  # it was for Buddy after all
            if YES.search(text) and len(text.split()) <= 4:
                return await self._llm(p["text"], conv, ctx)  # yes: answer what they said before
            return None  # they just said it again, or something new: answer that
        if p.get("intent") == "wanted":  # "Before that, you said: play some jazz. Still want it?"
            if YES.search(text) and len(text.split()) <= 6:
                return await self._llm(p["text"], conv, ctx)
            return None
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
                if p.get("id"):
                    self.alarms.set_sound(p["id"], n)
                if not p.get("id") or not self.settings["alarm_sound_picked"]:
                    self.settings.update({"default_alarm_sound": n, "alarm_sound_picked": True})  # their usual from now on
                return Reply(random.choice([f"Sound {_WORDS[n]} it is.", f"Lovely, sound {_WORDS[n]}.",
                                            f"Done, sound {_WORDS[n]}."]), intent="alarm_sound")
            self.alarms.set_sound(p["id"], int(self.settings["default_alarm_sound"]))
            return None  # something else entirely: keep the usual sound and treat it as a new request
        if p.get("intent") == "gap":  # "Sorry, I didn't catch what time you said. What time?" "Half seven."
            whole = unclear.mend(p["gap"].fill(text))
            it = intents.match(whole, self.now(), {}) if len(text.split()) <= 10 and "?" not in text else None
            if it and it.name in ("alarm", "alarm_in", "timer", "reminder") and not intents.match(text, self.now(), {}):
                return await self._intent(it, conv, ctx)
            return None  # something else: an ordinary line (the request itself is kept in wanted.py)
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

    async def _check(self, question: str, answer: str, ctx: dict, conv: Conversation | None = None) -> dict:
        """A strict, separate fact-checker. Returns {"verdict": correct | not_factual | unsure | wrong, "why": ...}."""
        evidence = "\n".join(f'- Web search for "{q}": {r[:1200]}' for q, r in ctx.get("searched", [])) or (
            f"- Looked up a moment ago: {self.research.found}" if self.research.live() else "(none)")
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
            await say(random.choice(["One sec.", "Hmm, one sec."]))  # not "let me double-check": no searching story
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
        return Reply("Sorry, I couldn't find anything solid on that, and I'd rather not guess.", reply.actions, model=reply.model, intent="llm")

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
        if conv.compacting or not conv.too_long():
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
        prompt = f'They said: "{said_by_user}"\nReply to reword: "{reply}"'
        try:
            with timing.span("reword"):
                # The weather's facts come from the weather service, nothing personal: Groq words it when it can
                # (free), Claude's fast model when it can't.
                said, _who = await asyncio.wait_for(
                    small_text(self.groq, self.llm, system, prompt, max_tokens=200, kind="reword"), timeout=4.0)
        except (asyncio.TimeoutError, LLMError, Exception) as e:  # noqa: BLE001 - never lose the reply
            log.info("rewording skipped: %s", e)
            return reply
        out = (said or "").strip().strip('"').strip()
        if out.strip(". ").upper() == MISMATCH:
            return None
        # Never let a reword drop a number (a time, a temperature) that was in the original.
        if not out or any(n not in out for n in re.findall(r"\d+", reply)):
            return reply
        return out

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
            memories=self.memory.render_for_prompt(),
        )

    def overhear(self, text: str) -> None:
        """Something was said near Buddy to someone else: kept a few minutes, so Buddy knows they're not alone."""
        self.overheard = [o for o in self.overheard if time.time() - o[0] < OVERHEARD_KEEP_S][-7:] + [(time.time(), text)]

    def _set_right_now(self) -> str:
        """What Buddy has set (alarms, timers, reminders, checks), so "move my alarm" is never "that was never set"."""
        now = time.time()
        rows = [f"{x.id}: {self.alarms.describe(x, now)}" for x in self.alarms.list()[:20]]
        out = "Set right now: " + ("; ".join(rows) if rows else "nothing") + "."
        if self.alarms.history(2):
            out += " What happened to them lately: " + "; ".join(self.alarms.history_text(2).split("; ")[-6:]) + "."
        if self.missed:
            out += (" They missed (it's said for you after this answer, so bring it up only if they ask): "
                    + "; ".join(self.missed) + ".")
        return out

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
            memories=self.memory.render_for_prompt())
        dynamic += "\n" + self._set_right_now()
        from .school_calendar import SchoolCalendar
        from datetime import timedelta as _td
        cal = SchoolCalendar(self.settings.data_dir)
        school = [f"Today: {cal.note(now.date()) or ('a school day' if cal.is_school_day(now.date()) else 'the weekend')}",
                  f"Tomorrow: {cal.note(now.date() + _td(days=1)) or ('a school day' if cal.is_school_day(now.date() + _td(days=1)) else 'the weekend')}"]
        dynamic += "\nSchool (Christ's School): " + " ".join(school)
        sp = getattr(self.music, "spotify", None)
        ctl = getattr(sp, "control", None)
        spotify_on = bool(ctl is not None and ctl.connected and self.settings.get("music_source", "spotify") == "spotify")
        if spotify_on:
            taste = ctl.taste_line()
            if taste:  # so "play that song I like by..." and "something I'd like" mean their music
                dynamic += "\n" + taste
        else:
            dynamic += "\nMusic plays from their music folder right now (Spotify isn't connected or is turned off)."
        library = getattr(self.music, "library", None)
        if library is not None and library.tracks and not spotify_on:
            names = library.playlists()
            if names:  # so "put the epic one on" means something without asking the music tool first
                dynamic += "\nTheir music playlists (the folders): " + ", ".join(names) + "."
        book = getattr(self, "contacts", None)
        if book is not None and book.list():
            # Just names and what's saved (never the numbers): enough to say "your dad, mum or sister?" at once.
            ways = "email, text or call" if self.settings["texting_on"] else "email or call"
            dynamic += f"\nContacts you can {ways} (contact_someone): {book.summary()}."
        line = self.skillbook.catalog_line()
        if line:
            dynamic += "\n" + line
        if getattr(self.online, "jobs", None):
            dynamic += "\nYour online jobs, as they really stand (never guess about them): " + self.online.status()
        if self._board is not None:
            block = self._board.context_block()
            if block:
                dynamic += "\n" + block
        if self.settings["sci_fi"]:
            dynamic += ("\nSci-fi mode is on: you can do long jobs in the background (in_background), plan a day "
                        "(plan_day) and do a few things on their Mac (mac: websites, not apps). go_online can also PLAY a "
                        "website's sound (a podcast, a radio station, a clip): use it when they ask to hear one.")
        return static, dynamic

    async def _llm(self, text: str, conv: Conversation, ctx: dict, tier: str = "fast",
                   allow_think: bool = True, note: str = "", force_search: bool = False) -> Reply:
        if THINK_REQUEST.search(text):
            tier = "smart"
        if tier == "smart":
            ctx["thought"] = True
            await say_while(ctx, "think")
        messages = await self._messages(text, conv, ctx, note, force_search)
        tools = self._offered_tools(allow_think)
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

    async def _messages(self, text: str, conv: Conversation, ctx: dict, note: str = "",
                        force_search: bool = False) -> list[dict]:
        """Everything Claude is sent for this line: the rules, how things stand, the chat, and the line itself."""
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
                       "again. Never say the first try missed, what you tried or that you're searching: just give the result. If it "
                       "still doesn't work, say in a few words that you couldn't find it.")
        if self._answers_with(text, conv) == self.settings["claude_smart_model"]:
            system += "\nWork this one out properly, then say it in at most three short sentences, the answer first."
        if ctx.get("redo"):
            who = selfknow.spoken_name(ctx.get("model", ""))
            system += (f"\nThey asked for their last question to be answered again, this time by you ({who}). Give "
                       "a fresh, careful answer to it; don't repeat the earlier answer word for word or say you're "
                       "a different model unless they ask.")
        if force_search:
            system += ("\nYour last answer to this didn't pass a fact-check. Use web_search to get current, reliable "
                       "facts before answering, and only say what the results support.")
        if ctx.get("hint"):
            # Something Buddy noticed (e.g. trouble hearing): offered once, gently, never pushed.
            system += f"\nWorth offering once, briefly, after you answer: {ctx['hint']} Only change anything if they say yes."
            ctx["hint_used"] = True
        several = self.people_known() != 1
        speaker = ctx.get("speaker") or ""
        if not several and speaker != "unknown voice":
            speaker = ""  # one person lives here: a name on every line told Claude nothing
        if speaker or (several and ctx.get("present")):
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
        system += self.wanted.context()
        system += self.research.context(text) + research.SHORT
        system += goal.context(conv, text)
        system += unclear.note(text, ctx.get("unsure") or ())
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
        for m in conv.history[send_from(len(conv.history)):]:
            content = m["content"]
            if m.get("speaker") and (several or m["speaker"] == "unknown voice"):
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
        messages.append({"role": "user", "turn": True,
                         "content": f"[{speaker}] {text}" if speaker else text})
        return messages

    # ---------- a head start (headstart.py) ----------
    def _weather_for_claude(self, intent, text: str) -> bool:
        """"Do I need a coat tomorrow?": Claude has the week's forecast in front of it, so it answers the question itself.
        (The ready-made weather, reworded by a second model to fit, took longer and fitted worse.)"""
        return (intent.name == "weather" and not PLAIN_WEATHER.match(text) and not intent.args.get("place")
                and getattr(self.llm, "ready", lambda: False)())

    def _for_claude(self, text: str, conv: Conversation) -> bool:
        """Will this line go to Claude? (Only looks: the quick rules, the coder's questions and small talk don't need it.)"""
        if (conv.pending or not text or len(text.split()) < 3 or THINK_REQUEST.search(text) or intents.wants_off(text)
                or intents.scifi_switch(text) is not None or homework.ASKING.search(text) or homework.plain_ask(text)
                or (smalltalk.is_small_talk(text) and not smalltalk.in_a_conversation(conv) and self.groq is not None
                    and self.groq.ready())  # (then Groq answers it)
                or intents.halts_music(text)):
            return False
        if self.online and self.online.busy and CANCEL_JOB.search(text.lower()):
            return False
        intent = intents.match(text, self.now(), {"pager": conv.pager is not None})
        if intent and (not self.settings["one_brain"] or intents.instant(intent.name, text)) \
                and not self._weather_for_claude(intent, text):
            return False
        return not (intents.plain(text) and QUICK_WORDS.search(text))

    async def head_start(self, text: str, conv: Conversation, ctx: dict):
        """Ask Claude now, on the words so far. A HeadStart for ctx["head"], or None if this line isn't for Claude."""
        text = unclear.mend(intents.fix_heard(intents.strip_wake(text)))
        if not self._for_claude(text, conv) or unclear.gap(text, ctx.get("unsure") or (), self.now()) or not getattr(self.llm, "ready", lambda: False)():
            return None
        messages = await self._messages(text, conv, dict(ctx))
        tools, model = self._offered_tools(), self._answers_with(text, conv)
        return headstart.HeadStart(
            headstart.fingerprint(messages, tools, "fast", model),
            lambda on_text: self.llm.chat(messages, tier="fast", tools=tools, max_tokens=LONGEST_ANSWER, on_text=on_text,
                                          **({"model": model} if model else {})))

    def _answers_with(self, text: str, conv: Conversation) -> str:
        """The model for this line: the one they chose, Sonnet for something to work out (and for what follows on from
        it), or "" for the everyday one."""
        chosen = selfknow.choice_for(conv, self.settings)
        if chosen or not self.settings["smart_questions"]:
            return chosen or ""
        smart = self.settings["claude_smart_model"]
        turns = getattr(conv, "turns", None) or []
        follows = (bool(turns) and turns[-1].get("model") == smart and time.time() - conv.last_active < 180
                   and len(text.split()) >= 3 and intents.match(text, self.now(), {}) is None)
        return smart if HARD.search(text) or follows or goal.live(conv, text) else ""

    async def _mine(self, ctx: dict) -> bool:
        """Before anything really happens (an alarm, a text, the music): has the "was that said to me?" check, which runs
        alongside, said yes? Thinking needn't wait for it; doing must. Can't tell in time: yes, as when speaking."""
        check = ctx.get("for_me")
        if check is None:
            return True
        await asyncio.wait({check}, timeout=4.0)
        return not (check.done() and not check.cancelled() and not check.exception() and check.result() is False)

    def _offered_tools(self, allow_think: bool = True) -> list[dict]:
        """The tools Claude sees: all of them, always in the same order, with the reuse marker on the last one. (They
        used to come and go in groups. Every change threw away Anthropic's saved copy of the whole prompt, and a tool
        that wasn't showing cost an extra round to fetch. Read from the saved copy, all of them cost less than that.)"""
        # 22 Dec 2026: think_harder is no longer offered. It answered twice over ("that's advice, so I'll think it through.
        # One sec.") for what HARD now sends straight to the better model.
        base = [t for t in TOOLS if t["function"]["name"] != "think_harder"]
        if not self.settings["sci_fi"]:
            base = [t for t in base if t["function"]["name"] not in SCIFI_TOOLS]
        if not self.settings["texting_on"]:
            base = [without_texting(t) if t["function"]["name"] == "contact_someone" else t for t in base]
        return [*base[:-1], {**base[-1], "cache": True}]

    async def _tool_loop(self, messages: list[dict], conv: Conversation, ctx: dict, tier: str,
                         tools: list[dict], request: str) -> Reply:
        actions: list[dict] = []
        confirmations: list[str] = []
        model = ""
        intent = "llm_deep" if tier == "smart" else "llm"
        on_text = ctx.get("on_text")  # speak the answer as it's written (speech.SpeechStream.feed)
        spoke: list[str] = []  # everything said so far, over all rounds
        # A sentence claiming something was done ("Added to what's next") is held back by the speech stream until a
        # tool has really done it, so a false claim is never said out loud (Dec 2026: "Added..." then "Sorry, I
        # hadn't actually done that").
        speech = ctx.get("speech")
        # They changed what they're looking for: nothing is said until a new search has run (research.py).
        must_search = not ctx.get("scheduled") and self.research.changes(request)
        gate = honesty.ClaimGate(lambda: ctx.get("tool_log", []), request) if speech is not None else None
        if gate is not None:
            speech.claim_gate = gate
            gate.wait_for_tool = must_search
            gate.whole, gate.is_note = goal.live(conv, request), goal.is_note
        for _ in range(6):  # room to try again when a tool comes back empty
            heard: list[str] = []

            def tap(delta: str) -> None:
                if not heard and spoke and delta and not delta[0].isspace():
                    delta = " " + delta  # a new round starts a new sentence ("I'm sure. Right...", not "sure.Right")
                heard.append(delta)
                spoke.append(delta)
                on_text(delta)

            chosen = ctx.get("model") or (self._answers_with(request, conv) if tier == "fast" else
                                          selfknow.choice_for(conv, self.settings))
            if chosen and not ctx.get("model") and selfknow.choice_for(conv, self.settings):
                ctx["model_chosen"] = True  # "use Sonnet for the rest of this chat"
            with timing.span("haiku"):
                head, res = ctx.pop("head", None), None
                if head is not None:  # begun while waiting to be sure they'd finished: use it if it's the same question
                    begun = head.take(headstart.fingerprint(messages, tools, tier, chosen or ""), tap if on_text else None)
                    timing.note("head_start", "used" if begun is not None else "not used")
                    if begun is not None:
                        try:
                            res = await begun
                        except LLMError:
                            if heard:
                                raise
                if res is None:
                    res = await self.llm.chat(messages, tier=tier, tools=tools,
                                              max_tokens=LONGEST_ANSWER, **({"model": chosen} if chosen else {}),
                                              **({"on_text": tap} if on_text else {}))
            model = res.model
            if gate is not None:
                speech.round_written()  # the round's last sentence goes past the gate now, not at the very end
            if not res.tool_calls:
                text = res.content or _joined(confirmations)
                if must_search and not ctx.get("tool_log"):
                    must_search = False  # asked once; if it still doesn't, the line wasn't about that
                    if gate is not None:
                        gate.drop()
                        gate.wait_for_tool = False
                    log.info("they changed what they want but no new search ran: asking for one")
                    messages.append(res.assistant_message)
                    messages.append({"role": "user", "content": research.NUDGE})
                    continue
                if (honesty.promise(text, ctx.get("tool_log", [])) and not ctx.get("promise_asked")
                        and not (self.online and self.online.busy)):
                    # "I'm checking" with nothing running: send it back to do it, unsaid.
                    ctx["promise_asked"] = True
                    if gate is not None:
                        gate.drop()
                    log.info("reply promised to check but no tool ran; asking for it to be done: %r", text[:120])
                    messages.append(res.assistant_message)
                    messages.append({"role": "user", "content": honesty.NUDGE_PROMISE})
                    continue
                claim = honesty.unbacked_claim(text, ctx.get("tool_log", []), request)
                if claim and not ctx.get("honesty_asked"):
                    # It says it did something, but no tool ran: ask once for it to be done properly (or admitted).
                    ctx["honesty_asked"] = True
                    unsaid = gate is not None and bool(gate.held)
                    if gate is not None:
                        gate.drop()  # never said: the second try is said instead
                    log.warning("reply claimed it %s but no tool ran; asking again%s: %r", claim,
                                " (held back, not said)" if unsaid else "", text[:120])
                    messages.append(res.assistant_message)
                    messages.append({"role": "user", "content": honesty.NUDGE_UNSAID if unsaid else honesty.NUDGE})
                    continue
                if claim:  # still claiming it: say plainly that it isn't done
                    log.warning("reply still claimed it %s with no tool; replaced", claim)
                    if gate is not None:
                        gate.drop()
                    return Reply(honesty.FALLBACK, actions, model=model, intent=intent, streamed=False)
                if gate is not None:
                    gate.release()
                return Reply(text, actions, model=model, intent=intent, streamed=bool(heard) and bool(res.content))
            names = [c["function"]["name"] for c in res.tool_calls]
            if gate is not None and (gate.whole or must_search) and READ_ONLY.issuperset(names):
                gate.drop()  # written before it looked: notes to itself, or the old answer (23 Dec 2026: "They want new places. A fresh search is needed.")
            if "think_harder" in names and tier != "smart":
                # A harder one: "one sec", then the smarter model answers it (no asking first, since Dec 2026).
                return await self._llm(request, conv, ctx, tier="smart", allow_think=False)
            if not READ_ONLY.issuperset(names) and not await self._mine(ctx):
                return Reply("", intent="not_for_you")  # it was said to someone else: nothing is done
            messages.append(res.assistant_message)
            info_needed = False
            ready: dict[int, tuple] = {}
            if len(names) > 1 and READ_ONLY.issuperset(names):  # several look-ups: all at once, not one after another
                ready = dict(enumerate(await asyncio.gather(*(
                    self._run_tool(c["function"]["name"], _args(c), conv, ctx) for c in res.tool_calls))))
            for i, call in enumerate(res.tool_calls):
                name = call["function"]["name"]
                args = _args(call)
                if name == "go_quiet":  # turn off without a word, like "off"
                    self._music_off()
                    return Reply("", actions + [{"type": "stop"}, {"type": "sleep"}], model=model, intent="off")
                if name == "drop_topic":
                    topic = str(args.get("topic", "")).strip()[:80]
                    if topic and topic not in conv.dropped:
                        conv.dropped.append(topic)
                result, confirm, acts = ready[i] if i in ready else await self._run_tool(
                    name, args, conv, ctx) if name != "drop_topic" else (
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
            if gate is not None:
                gate.release()  # "Added it." written before the tool call: true now, so say it
            # "Have I got any alarms, and if not set one": the confirmation alone would leave the question unanswered.
            asked_too = (self.settings["one_brain"] and not intents.plain(request) and ASKS_TOO.search(request))
            if not info_needed and confirmations and not asked_too and not ctx.get("scheduled"):
                # (a scheduled check still writes its own message: what it found, and the reminder it set)
                # Every call was an action with its own confirmation: skip a second model round trip.
                return Reply(_joined(confirmations), actions, model=model, intent="llm_tools")
        return Reply(_joined(confirmations) or "Oops, I got myself a bit tangled up there. Mind asking me that again?", actions,
                     model=model, intent="llm_tools")


