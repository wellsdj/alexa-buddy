"""What Buddy knows about itself, and choosing which model answers (Dec 2026).

Wells: "Buddy doesn't really know much about itself, like what model it used for that thing it just said. It can't
choose which model it uses very well if I ask it to." So:
  - every answer is written down with which model made it and why (record_turn), so "what model did you use for that?"
    is answered from what really happened, at once and for free, never guessed;
  - "use Sonnet for that" answers the last question again with Sonnet; "use Sonnet for the rest of this chat" and
    "always use Sonnet" last longer; "back to Haiku" undoes it (choice_for / set_choice);
  - Claude gets a full fact sheet about Buddy (about_me) when it's asked about itself.

Only Claude Haiku 5.5 and Claude Sonnet 5.5 answer (Wells's rule). Opus isn't used. Groq (free) only ever gets small
jobs with nothing personal in them (small talk, wording the weather), so it can't be picked for a conversation.
"""
from __future__ import annotations

import re
import time

from . import tts, version

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"
ANSWER_MODELS = {"haiku": HAIKU, "sonnet": SONNET}
CHAT_CHOICE_S = 30 * 60  # "for the rest of this chat": until 30 minutes of quiet, like the conversation itself

# Said aloud: what each model is called, and what it's like.
_NAMES = (
    ("claude-haiku", "Claude Haiku 5.5"),
    ("claude-sonnet", "Claude Sonnet 5.5"),
    ("claude-opus", "Claude Opus"),
    ("groq/", "the free Groq model, GPT-OSS 120B"),
)
ABOUT_MODEL = {
    "haiku": "my everyday model: quick and cheap, about a dollar per million tokens read",
    "sonnet": "my bigger model: smarter and better at hard or long things, but about three times the price and "
              "a bit slower",
}

# How people say the models' names, and how the speech-to-text writes them.
_PICK = (
    ("sonnet", r"sonn?ets?|sonic|sonny|sonate|sun it|the (?:big|bigger|smart|smarter|best|clever|cleverer) (?:model|one|brain)"),
    ("haiku", r"hai ?kus?|hi ?coo|high ?coo|haikou|hike ?you|the (?:normal|usual|quick|quicker|fast|faster|cheap|cheaper|small|smaller|little) (?:model|one|brain)"),
    ("opus", r"opus|opas|oh ?pus"),
    ("groq", r"groq|grok|grock|grog"),
)


def spoken_name(model: str) -> str:
    """"claude-sonnet-5-5" -> "Claude Sonnet 5.5"; "" -> ""."""
    m = (model or "").lower()
    for start, name in _NAMES:
        if m.startswith(start):
            return name
    return model or ""


def short(model: str) -> str:
    """"claude-sonnet-5-5" -> "sonnet"."""
    m = (model or "").lower()
    for key in ("haiku", "sonnet", "opus"):
        if key in m:
            return key
    return "groq" if m.startswith("groq/") else ""


def pick(text: str) -> str | None:
    """Which model they named: "haiku", "sonnet", "opus", "groq" or None."""
    t = (text or "").lower()
    for key, pat in _PICK:
        if re.search(rf"\b(?:{pat})\b", t):
            return key
    return None


# ---------- the choice: one answer, this chat, or always ----------

def choice_for(conv, settings) -> str:
    """The model to answer with now, if they chose one ("" = the usual: settings decide)."""
    c = getattr(conv, "model_choice", None) or {}
    if c.get("model") and time.time() - float(c.get("t", 0)) < CHAT_CHOICE_S:
        return c["model"]
    if c:
        conv.model_choice = None
    return ""


def set_choice(conv, settings, key: str, scope: str) -> str:
    """Make the choice. Returns what to say. scope: "chat" | "always" | "reset"."""
    if scope == "reset":
        conv.model_choice = None
        settings.update({"claude_fast_model": HAIKU, "claude_smart_model": SONNET})
        return ("Back to normal: Haiku for everyday answers, and Sonnet when something needs more thought.")
    refusal = refuse(key)
    if refusal:
        return refusal
    model = ANSWER_MODELS[key]
    if scope == "always":
        conv.model_choice = None
        settings.update({"claude_fast_model": model})
        if key == "sonnet":
            return ("Done. From now on Sonnet answers everything. It's smarter, but about three times the price and "
                    "a little slower. Say \"back to Haiku\" to switch back.")
        return "Done. Haiku answers everyday things again, and Sonnet still takes the hard ones."
    conv.model_choice = {"model": model, "t": time.time()}
    return f"Okay, {spoken_name(model)} for the rest of this chat."


def refuse(key: str | None) -> str:
    """Why that model can't be used ("" if it can)."""
    if key == "opus":
        return ("I only use Haiku and Sonnet. Opus is the biggest and costs about five times what Haiku does, "
                "so you've kept it off. Sonnet's the smartest I've got.")
    if key == "groq":
        return ("Groq is free, but I only give it small jobs with nothing personal in them, like small talk and "
                "wording the weather, so I won't put our chat through it. I can use Haiku or Sonnet.")
    if key not in ANSWER_MODELS:
        return "I can use Haiku, my quick everyday model, or Sonnet, my bigger one. Which would you like?"
    return ""


def chat_touch(conv) -> None:
    """Talking keeps a "for the rest of this chat" choice going (it ends after 30 minutes of quiet)."""
    c = getattr(conv, "model_choice", None)
    if c and c.get("model"):
        c["t"] = time.time()


# ---------- what happened on each turn ----------

def record_turn(conv, text: str, reply, ctx: dict, cost_usd: float) -> None:
    """Write down how this answer was made, for "what model did you use for that?"."""
    if not reply.text and reply.intent not in ("music", "off", "stop"):
        return
    why = _why(reply, ctx)
    row = {"t": time.time(), "heard": (text or "")[:120], "said": (reply.text or "")[:160],
           "model": reply.model or "", "intent": reply.intent or "", "why": why,
           "tools": list(dict.fromkeys(ctx.get("tools", [])))[:8], "cost_usd": round(cost_usd, 5)}
    if ctx.get("checked"):
        row["checked"] = ctx["checked"]
    conv.turns = (getattr(conv, "turns", None) or [])[-11:] + [row]


def _why(reply, ctx: dict) -> str:
    if ctx.get("model_asked"):
        return "you asked for it"
    if not reply.model:
        return "it was a quick command, so a built-in rule answered it: no AI model, instant and free"
    if reply.model.startswith("groq/"):
        return "it was small talk with nothing personal in it, so the free Groq model answered"
    if ctx.get("model_chosen"):
        return "you chose it for this chat"
    if ctx.get("thought") or reply.intent == "llm_deep":
        return "it needed more thought, so it went to my bigger model"
    if reply.model.startswith("claude-sonnet"):
        return "it was something to work out, so my smarter model answered"
    return "it's my everyday model for quick answers"


def last_turn(conv) -> dict | None:
    turns = getattr(conv, "turns", None) or []
    return turns[-1] if turns else None


def say_money(usd: float) -> str:
    from .spend import USD_TO_GBP
    pence = usd * USD_TO_GBP * 100
    if pence <= 0:
        return "nothing"
    if pence < 0.1:
        return "less than a tenth of a penny"
    if pence < 1:
        return f"about {pence:.1f}p"
    return f"about {round(pence)}p"


def explain_last(conv, settings) -> str:
    """"What model did you use for that?", answered from the record."""
    t = last_turn(conv)
    if t is None:
        return ("I haven't answered anything yet in this chat. Normally Haiku answers everyday things and Sonnet "
                "takes the harder ones.")
    model = t.get("model") or ""
    if not model:
        line = "That one didn't use an AI model at all: it was a quick command, so a built-in rule did it, instantly and for free."
    else:
        line = f"That was {spoken_name(model)}, because {t['why']}."
        if t.get("checked") == "correct":
            line += " Sonnet fact-checked it too."
        if t.get("cost_usd"):
            line += f" It cost {say_money(t['cost_usd'])}."
    chosen = choice_for(conv, settings)
    if chosen:
        line += f" You've got me on {spoken_name(chosen)} for this chat."
    return line


def explain_setup(conv, settings) -> str:
    """"What model are you using?", in a sentence or two."""
    fast, smart = settings["claude_fast_model"], settings["claude_smart_model"]
    chosen = choice_for(conv, settings)
    if chosen:
        now = f"Right now you've got me on {spoken_name(chosen)} for this chat."
    elif short(fast) == "sonnet":
        now = "Right now Sonnet answers everything, because you asked for it."
    else:
        now = f"{spoken_name(fast)} answers everyday things, and {spoken_name(smart)} takes anything harder."
    return now + " You can say \"use Sonnet for that\" or \"use Sonnet for the rest of this chat\"."


# ---------- notes that contradict what Buddy knows about itself ----------
# Dec 2026: an old memory note made Buddy say "my version number is zero point one" for days, and another made it say
# there was no sci-fi mode. What Buddy is, is known from the code (version.py, the modes), never from a remembered chat,
# so memory drops any note (or part of a note) that says otherwise.

_NUM = (r"(?:\d+(?:\.\d+)?|(?:zero|one|two|three|four|five|six|seven|eight|nine|ten)"
        r"(?: point (?:zero|oh|one|two|three|four|five|six|seven|eight|nine|\d+))?)")
_VERSION_CLAIM = re.compile(rf"\bversion(?: number)?\b(?:\W+\w+){{0,4}}?\W+({_NUM})\b", re.I)
_ABOUT_BUDDY = re.compile(r"\bbuddy\b|\bits version\b|\byour version\b|\bthe assistant\b|\bthe voice assistant\b", re.I)
_NO_VERSION = re.compile(r"\bno version number\b|\b(?:every|each) (?:update|release)\b[^.;]{0,40}\bnew version number\b",
                         re.I)
_NO_SCIFI = re.compile(
    r"\bno sci-?\s?fi mode\b|"
    r"sci-?\s?fi mode\b[^.;]{0,25}\b(?:doesn'?t|does not|isn'?t|is not|can'?t|cannot|can not|won'?t) "
    r"(?:exist|be turned on|be switched on|be switched|be turned|work|available|a thing|there)|"
    r"\b(?:can'?t|cannot|can not|unable to|doesn'?t know how to) (?:turn|switch|put) (?:on |the )?sci-?\s?fi mode", re.I)
_SPLIT = re.compile(r"(;\s+|(?<=[.!?])\s+)")


def _current_version_forms() -> set[str]:
    n = version.UPDATE_NUMBER
    major = n.split(".")[0]
    words = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five"}
    forms = {n, major, n.replace(".", " point "), f"{major} point 0"}
    if major in words:
        forms |= {words[major], f"{words[major]} point zero", f"{words[major]} point oh"}
    return {f.lower() for f in forms}


def contradicts_facts(clause: str) -> bool:
    """One sentence of a note says something about Buddy's version or modes that isn't so."""
    if _NO_VERSION.search(clause) or _NO_SCIFI.search(clause):
        return True
    if _ABOUT_BUDDY.search(clause):
        for m in _VERSION_CLAIM.finditer(clause):
            if m.group(1).lower() not in _current_version_forms():
                return True
    return False


def clean_note(text: str) -> str:
    """The note without any part that contradicts what Buddy knows ("" if nothing true is left). A note with nothing
    wrong in it comes back exactly as it was."""
    pieces = _SPLIT.split(text or "")
    clauses = list(zip(pieces[0::2], pieces[1::2] + [""]))
    kept = [(c, d) for c, d in clauses if not contradicts_facts(c)]
    if len(kept) == len(clauses):
        return text
    if not kept:
        return ""
    out = "".join(c + (d or " ") for c, d in kept[:-1]) + kept[-1][0]
    return out if out.rstrip().endswith((".", "!", "?")) else out.rstrip() + "."


# ---------- the fact sheet (the about_me tool) ----------

def ears_line() -> str:
    """Which speech-to-text is really installed and used, read from the models folder (Dec 2026: it couldn't say)."""
    from . import stt
    found = []
    for d, name in ((stt.PARAKEET_DIR, "NVIDIA Parakeet TDT 0.6B v2" if stt.PARAKEET_DIR == stt.PARAKEET_OLD else "NVIDIA Parakeet Unified 0.6B"), (stt.EARS_DIR, "Moonshine base (the backup)")):
        if d.is_dir():
            mb = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) / 1e6
            found.append(f"{name}, folder {d.name}, {mb:.0f} MB")
    try:
        from importlib.metadata import version as v
        runs = f", run by sherpa-onnx {v('sherpa-onnx')}"
    except Exception:  # noqa: BLE001
        runs = ""
    return ("; ".join(found) or "NVIDIA Parakeet Unified 0.6B speech-to-text") + runs + (
        ". The first one listed is in use. On the Mac, free and private. It writes a sentence down at each pause, not word by word.")


def fact_sheet(brain, conv, topic: str = "all") -> str:
    """Everything Buddy knows about itself, for Claude to answer from (said in its own words)."""
    s = brain.settings
    parts: dict[str, str] = {}
    fast, smart, judge = s["claude_fast_model"], s["claude_smart_model"], s["claude_judge_model"]
    chosen = choice_for(conv, s)
    groq = getattr(brain, "groq", None)
    groq_line = (f"Groq ({s['groq_model']}, free, {groq.calls_today()} of {s['groq_daily_calls']} calls used "
                 "today): only small jobs with nothing personal (small talk at the start of a chat, wording the "
                 "weather and timers). Never your conversations." if groq is not None and s["groq_enabled"]
                 else "Groq (free) is switched off.")
    parts["models"] = "\n".join([
        "MODELS (which one does what):",
        f"- Everyday answers: {spoken_name(fast)} ({fast}).",
        f"- Harder questions, planning, advice and longer writing (\"one sec\" first, the think_harder step): "
        f"{spoken_name(smart)} ({smart}).",
        f"- Checking whether something was said to you, and fact-checking answers: {spoken_name(judge)} ({judge}).",
        f"- Web searches: {spoken_name(smart)} with Anthropic's web search.",
        f"- {groq_line}",
        "- Quick commands (alarms, timers, volume, stop, the timetable...): no AI model at all, built-in rules.",
        "- Hearing: " + ears_line(),
        "- \"Hey buddy\": the hey-buddy wake word model (openWakeWord based), on the Mac. Speech detection: Silero VAD.",
        "- Knowing voices: NVIDIA TitaNet small (about 40 MB), on the Mac; voiceprints never leave it.",
        f"- Your voice: ElevenLabs ({tts.eleven_voice_name(s)}); the free Piper voice ({tts.free_voice_name(s)}) "
        "when today's ElevenLabs share is used up or ElevenLabs is down (more under YOUR VOICE).",
        "- Only Haiku 5.5 and Sonnet 5.5 ever answer (Wells's rule): never Opus.",
        "- They can choose: \"use Sonnet for that\" (that one answer, again), \"use Sonnet for the rest of this "
        "chat\", \"always use Sonnet\", \"back to Haiku\" (or \"back to the normal model\"). Use choose_model for these.",
        f"- Right now: {'chosen for this chat: ' + spoken_name(chosen) if chosen else 'the usual (no choice made)'}.",
    ])
    try:
        parts["voice"] = tts.voice_facts(s, getattr(brain, "tts", None))
    except Exception:  # noqa: BLE001 - a fact sheet without the voice is still a fact sheet
        parts["voice"] = "YOUR VOICE: not available right now."
    turns = (getattr(conv, "turns", None) or [])[-6:]
    if turns:
        lines = ["LAST FEW ANSWERS (newest last; what made each):"]
        for t in turns:
            who = spoken_name(t["model"]) if t.get("model") else "no model (a built-in rule)"
            cost = f", cost {say_money(t['cost_usd'])}" if t.get("cost_usd") else ""
            tools = f", tools: {', '.join(t['tools'])}" if t.get("tools") else ""
            lines.append(f'- "{t["heard"][:60]}" -> {who} ({t["why"]}{tools}{cost})')
        parts["last_answer"] = "\n".join(lines)
    else:
        parts["last_answer"] = "LAST FEW ANSWERS: none yet in this chat."
    try:
        from . import spend
        m = spend.get(s).summary()
        parts["costs"] = (f"COSTS (my own count of the Claude bill): today £{m['today_gbp']:.2f}, this month "
                          f"£{m['month_gbp']:.2f}, {m['calls']} Claude calls this month. Haiku is $1 per million "
                          "tokens in and $5 out; Sonnet $3 and $15. Groq, the speech-to-text, the wake word and "
                          "voice recognition are free. The voice uses ElevenLabs credits (a daily budget).")
    except Exception:  # noqa: BLE001 - a fact sheet without costs is still a fact sheet
        parts["costs"] = "COSTS: not available right now."
    parts["hardware"] = "\n".join([
        f"WHAT YOU ARE: {s['assistant_name']}, version {version.UPDATE_NUMBER} (Buddy 2). Built by Wells with "
        "Claude Code; the code is on GitHub (wellsdj/alexa-buddy).",
        "- The brain is a program on Wells's Mac (a FastAPI server, Python). Everything you think happens there.",
        "- The desk unit is a small ESP32-S3 board (8 MB of extra memory, 16 MB of storage) with a microphone, a "
        "light strip and a sound chip (PCM5102) wired into the radio's AUX input: that's your speaker. It streams "
        "the mic to the Mac over Wi-Fi and plays what the Mac sends back. It has no classic Bluetooth audio.",
        "- Music comes from Wells's Spotify: the Spotify app on the Mac plays it, and a small helper (Buddy Audio) "
        "takes its sound to the radio instead of the Mac's speakers. The \"Buddy Music\" folder on the Mac too, "
        "when he asks for the folder.",
        "- The web page (Buddy's controls, the progress website) runs on the Mac too.",
    ])
    parts["modes"] = "\n".join([
        "YOUR MODES (you do have these; never say you don't):",
        f"- Sci-fi mode (right now: {'on' if s['sci_fi'] else 'off'}): they say \"sci-fi mode on\" or \"sci-fi mode off\". "
        "On, they can talk over you without \"hey buddy\", long jobs run in the background, you speak up when "
        "something matters, plan days and do a few things on the Mac.",
        "- Quiet mode: \"be quiet for an hour\" (or a time): you stay silent until it ends, or \"quiet mode off\".",
        "- Your Buddy 2 opening: they say \"introduce v2\" (or \"introduce version two\") and you play your big recording, "
        "a boom, music, Rupert's voice and a second boom, through the radio. You DO have this; never say you don't. "
        "It's handled by a built-in rule, so you never need a tool for it.",
    ])
    record = getattr(getattr(brain, "music", None), "state", None)
    parts["music"] = record.facts() if record is not None else "NOW PLAYING: nothing."
    insight = ""
    if getattr(brain, "insight", None):
        try:
            insight = brain.insight()
        except Exception:  # noqa: BLE001
            insight = ""
    parts["health"] = "HOW YOU'RE DOING:\n" + (insight or "no numbers yet.")
    from .skills import TOOLS
    parts["abilities"] = "WHAT YOU CAN DO (your tools; some show only when needed, via more_tools):\n" + "\n".join(
        f"- {t['function']['name']}: {_first_sentence(t['function']['description'])}" for t in TOOLS)
    order = ("hardware", "modes", "music", "models", "voice", "last_answer", "costs", "health", "abilities")
    if topic in parts:
        return parts[topic]
    if topic == "settings":
        from .tuning import describe
        return "YOUR SETTINGS:\n" + describe(s)
    return "\n\n".join(parts[k] for k in order)


def _first_sentence(text: str) -> str:
    text = " ".join((text or "").split())
    m = re.match(r"(.+?[.!?])(\s|$)", text)
    return (m.group(1) if m else text)[:160]
