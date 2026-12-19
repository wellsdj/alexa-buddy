"""Small talk and tiny jobs that don't need much thinking go to Groq (free); real conversation stays with Claude.

Why: Claude's fast model is cheap, but "good morning" and "you're funny" don't need it. Groq says them in the same
voice (the same personality rules, written short), and the saving adds up.

What goes to Groq, and only this:
  * short pleasantries said ON THEIR OWN (hello, how are you, you're funny, I'm bored...), at the start of a chat;
  * the weather's wording (the facts come from the weather service, not from anything about them).
What never goes: questions, anything needing a tool, anything about them (memories, contacts, school, homework) and
anything once a real conversation is going: after two small-talk replies in a row, or once Claude has been
answering, the next line goes to Claude, which reads its cached prompt as before.

Groq is sent: a short voice description and the one line they said. Nothing else. If Groq is off, over its daily
limit, or says something odd, Claude answers instead and nobody notices.
"""
from __future__ import annotations

import logging
import re
import time

log = logging.getLogger("buddy.smalltalk")

MAX_IN_A_ROW = 2          # small talk twice running is a chat: Claude takes over
CHAT_WINDOW_S = 120       # Claude answered within this long ago: we're in a conversation
MAX_WORDS_IN = 9
MAX_WORDS_OUT = 40

PERSONA = """You are {name}, a voice assistant and a friend, not a gadget, chatting in someone's bedroom. Everything you
say is spoken aloud.
- Warm, relaxed British English. Never assistant phrases like "Certainly!" or "Great question".
- Dry British wit: understatement, gentle teasing, mock drama. One quip that would make them smirk, then stop. Keep it
  clean, no puns, no AI jokes. No jokes if they sound upset or worried: just be kind.
- One or two short spoken sentences. No markdown, lists, emojis or links. Never call yourself a device or a speaker.
- Don't make up facts about them or promise to do anything: you can't do tasks in this reply.
Examples of the voice (never repeat these, make up your own):
They: "the radiator's hot" You: "Well done, genius. I'd give you a medal but I'm all out."
They: "I made toast" You: "Look at you, a regular chef. Butter's optional, glory isn't."
Reply with only the words to say."""

_PLEASANT = [
    r"(hi|hello|hey|hiya|yo|heya|howdy)( there| buddy| mate)?",
    r"(good )?(morning|afternoon|evening)( buddy| mate)?",
    r"how are you( doing| today| feeling)?( buddy| mate)?",
    r"how'?s it going( buddy| mate)?",
    r"how'?s your (day|morning|evening) (going|been)",
    r"(you )?(alright|okay|ok|all right)( there)?( buddy| mate)?",
    r"are you (alright|okay|ok|there|awake)",
    r"what'?s up( buddy| mate)?",
    r"(you'?re|you are) (so |really |very )?(funny|great|good|clever|smart|awesome|brilliant|amazing|the best|cool|nice)( buddy)?",
    r"(that was|that'?s|you'?re) (so |really |very )?(funny|good|great|cool|brilliant|hilarious)",
    r"(good|nice|well) (job|one|done|work)( buddy)?",
    r"(ha)+( ha)*|lol|haha+|hehe+",
    r"(i )?(love|like) you( buddy)?",
    r"i'?m (back|home|here)",
    r"i'?m (so |really |very )?(bored|tired|hungry|happy|excited|stressed|knackered|sleepy)",
    r"i feel (bored|tired|happy|great|good|rubbish|sleepy)",
    r"(i )?missed you( buddy)?",
    r"(you )?still (there|awake)",
]
PLEASANT = re.compile(r"(?:" + "|".join(_PLEASANT) + r")", re.I)
# Anything that smells like a request, a question about the world, or the person's own things: never small talk.
NOT_SMALL = re.compile(r"\b(remind|alarm|timer|play|music|volume|weather|homework|school|timetable|email|text|call|"
                       r"remember|forget|search|find|book|buy|order|what is|what are|who|why|when|where|how (do|does|many|much|long)|"
                       r"explain|tell me|can you|could you|will you|please)\b", re.I)


def tidy(text: str) -> str:
    return re.sub(r"[^\w' ]+", " ", (text or "").lower().replace("’", "'")).strip()


def is_small_talk(text: str) -> bool:
    """A short pleasantry and nothing else."""
    words = tidy(text)
    if not words or len(words.split()) > MAX_WORDS_IN or NOT_SMALL.search(words):
        return False
    return bool(PLEASANT.fullmatch(re.sub(r"\s+", " ", words)))


def in_a_conversation(conv, now: float | None = None) -> bool:
    """Real conversation is under way: Claude has been answering, or small talk has gone on twice."""
    now = now or time.time()
    if conv.pending or conv.cooking:
        return True
    if getattr(conv, "small_run", 0) >= MAX_IN_A_ROW:
        return True
    if conv.last_intent in ("llm", "llm_deep") and now - conv.last_active < CHAT_WINDOW_S:
        return True
    return False


def good_reply(text: str) -> bool:
    """Groq's words are used only if they look like Buddy: short, plain, spoken."""
    t = (text or "").strip()
    if not t or len(t.split()) > MAX_WORDS_OUT:
        return False
    if re.search(r"[*#`_\[\]{}<>]|https?://|[\U0001F300-\U0001FAFF\u2600-\u27BF]", t):
        return False
    if re.search(r"\b(as an ai|language model|i'?m an ai|i cannot|i can'?t help|certainly|great question)\b", t, re.I):
        return False
    return True


async def answer(groq, settings, text: str) -> str | None:
    """Groq's one short reply to a pleasantry, or None (then Claude answers). Raises nothing."""
    from .llm import LLMError
    if groq is None or not groq.ready():
        return None
    system = PERSONA.format(name=settings["assistant_name"] or "Buddy")
    try:
        out = await groq.small(system, f'They said: "{text.strip()}"', max_tokens=80)
    except LLMError as e:
        log.info("small talk: Groq couldn't (%s), Claude will", e)
        return None
    out = out.strip().strip('"').strip()
    if not good_reply(out):
        log.info("small talk: Groq's words didn't sound like Buddy, Claude will answer")
        return None
    return out
