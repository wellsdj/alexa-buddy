"""Which tools Buddy shows Claude on a turn.

Claude is sent the description of every tool on every turn, and all of it is paid for in tokens: about 4,250 of
them with all 35 tools, most of it for things that are rarely wanted (booking things online, emailing, Wi-Fi...).
So a turn shows the everyday tools always (the "core"), plus a group only when the words of the request, or
something already used in this conversation, point at it.

Nothing is ever out of reach: there is one extra tool, more_tools, and Claude calls it to ask for a group it can't
see ("more_tools(group='messages')"). The group appears on the next step of the same turn. Words that trigger a group
are deliberately broad: showing a group that wasn't needed costs a few tokens, missing one costs an extra step.

The core always comes first and in the same order, with a cache marker on its last tool, so Anthropic can reuse
(at a tenth of the price) everything up to there on every turn, whichever groups follow.
"""
from __future__ import annotations

import json
import re

# Tools that every turn can use (the order Claude sees them in; kept steady so the cache can be reused).
CORE = ("set_alarm", "set_timer", "set_reminder", "list_alarms", "change_alarm", "cancel_alarm", "get_weather", "remember", "forget",
        "update_memory", "set_volume", "music", "go_quiet", "drop_topic", "timetable", "school", "web_search",
        "think_harder")

# group -> (what it holds, in words Claude reads; tools; words in the request that show it)
GROUPS: dict[str, tuple[str, tuple[str, ...], re.Pattern]] = {
    "messages": (
        "email, text or call someone; smart reminders that check something for you later",
        ("contact_someone", "schedule_check"),
        re.compile(r"\b(e-?mails?|texts?|sms|messages?|call|phone|ring|contacts?|send|tell (him|her|them)|"
                   r"let \w+ know|check|every|each|whenever|daily|weekly|dad|mum|mom|sister|brother|nan|nana|"
                   r"grand\w+)\b", re.I)),
    "online": (
        "jobs on websites and bookings, saving logins, long jobs in the background, how an online job is going",
        ("go_online", "online_job", "save_account", "in_background"),
        re.compile(r"\b(book\w*|web ?sites?|online|log ?in|sign ?in|accounts?|passwords?|usernames?|research|"
                   r"look (into|up)|compare|find out|background|status|how'?s (it|that|the \w+) going|jobs?|tennis|order|buy|shop\w*|"
                   r"portal|reserv\w+|tickets?)\b", re.I)),
    "jobs": (
        "run look-only commands in their test folder (count, list or find files, disk space), watched by a small "
        "program; check, change, pause or stop that job",
        ("job",),
        re.compile(r"\b(jobs?|commands?|terminal|shell|folders?|files?|disk|space|storage|how many|biggest|largest|"
                   r"count|list|find|dry run|plan it|steps?|pause|stop|carry on|run)\b", re.I)),
    "skills": (
        "saved know-how: run, teach, change or forget a skill (bedtime story, quiz me, and ones they teach you)",
        ("skill",),
        re.compile(r"\b(skills?|teach|learn|routine)\b", re.I)),
    "progress": (
        "the progress website: add to what's next, add a to-do for them, move something to shipped, read what's next",
        ("progress",),
        re.compile(r"\b(web ?site|progress page|roadmap|what'?s next|next list|buddy'?s plan|the plan)\b", re.I)),
    "projects": (
        "their code projects: list, add, BUDDY.MD rules, review code (the code tool changes code)",
        ("project",),
        re.compile(r"\b(project|projects|repo|repository|code|codebase|buddy\.? ?md|review|git|commit|pytest|tests?)\b", re.I)),
    "coding": (
        "write or change code like Claude Code (in a project or in Buddy itself, price said first), and their GitHub repos",
        ("code", "github"),
        re.compile(r"\b(code|coding|coder|program\w*|fix|bugs?|features?|functions?|scripts?|change (the code|how you)|"
                   r"add (a|an|the)|github|repos?|repository|pull requests?|branch|clone|keep it|put it live|undo that|"
                   r"send it to github|your own code)\b", re.I)),
    "travel": (
        "journey times, routes and when to leave (TfL, driving), Google Maps on the Mac, share prices and their stock list",
        ("journey", "stocks"),
        re.compile(r"\b(journey|journeys|route|directions?|maps?|google maps|navigat\w*|how long (does it|will it|to)|"
                   r"get (to|there)|travel|commute|train|tube|bus|drive|driving|walk|cycle|leave (by|at)|arrive|"
                   r"stocks?|shares?|share price|ftse|nasdaq|s ?& ?p|dow jones|bitcoin|market|ticker|invest\w*)\b",
                   re.I)),
    "files": (
        "find, list and read their own files (Documents, Desktop, Downloads), read-only",
        ("files",),
        re.compile(r"\b(files?|documents?|downloads?|desktop|folders?|pdfs?|cv|essay|notes?|find my|open my|read my)\b", re.I)),
    "study": (
        "revision progress, saving notes, cooking mode, planning a day, looking back at earlier chats",
        ("study_progress", "notes", "cooking", "plan_day", "past_chats"),
        re.compile(r"\b(revis\w*|study\w*|lessons?|maths?|notes?|write (this|that) down|lists?|cook\w*|recipes?|"
                   r"ingredients?|plan|sort out|earlier|yesterday|last (time|week|night)|before|chats?|"
                   r"said|talked|told you)\b", re.I)),
    "device": (
        "yourself (which model answered, what you're made of, costs, everything you can do), choosing the model, "
        "your own settings, Wi-Fi, voices, the Mac, the check-up file, erasing all memories",
        ("get_settings", "change_setting", "wifi", "switch_voice", "mac", "checkup", "clear_memory", "about_me",
         "choose_model"),
        re.compile(r"\b(settings?|wi-?fi|network|voices?|speed|fast|slow|credits?|battery|mac|laptop|computer|"
                   r"check-?up|fix|improve|feedback|clear|erase|wipe|everything about me|version|update|spen[dt]|"
                   r"sci-?fi|mode|brightness|lights?|quiet hours|models?|haiku|sonnet|opus|groq|grok|yourself|"
                   r"about you|who (made|built) you|what are you|how do you (work|know)|your (brain|code|board|chip|"
                   r"memory)|a\.?i\.?|claude|smarter|cleverer|cheaper)\b", re.I)),
}

MORE = "more_tools"


def more_tools_tool() -> dict:
    names = ", ".join(f"{g} ({GROUPS[g][0]})" for g in GROUPS)
    return {"type": "function", "function": {
        "name": MORE,
        "description": ("Some of your tools are hidden to keep things quick. If none of the tools you can see fit what "
                        "they want, call this with the group that does, then use its tools straight away. Groups: "
                        + names + "."),
        "parameters": {"type": "object", "properties": {"group": {"type": "string", "enum": list(GROUPS)}},
                       "required": ["group"]}}}


def groups_for(request: str, loaded: list[str]) -> list[str]:
    """Groups to show: any already used in this conversation, and any the request's words point at."""
    out = [g for g in GROUPS if g in loaded]
    out += [g for g, (_, _, pat) in GROUPS.items() if g not in out and pat.search(request or "")]
    return out


def select(all_tools: list[dict], request: str, loaded: list[str],
           always: tuple[str, ...] = ()) -> tuple[list[dict], list[str]]:
    """(tools to send, the groups they include). all_tools is the full list in Claude's usual order.
    always: extra tools to show on every turn (the sci-fi ones while that mode is on)."""
    by_name = {t["function"]["name"]: t for t in all_tools}
    shown = groups_for(request, loaded)
    core = [by_name[n] for n in CORE if n in by_name]
    more = more_tools_tool()
    marked = [*core, {**more, "cache": True}]  # the cache marker closes the part that is the same every turn
    want = {n for g in shown for n in GROUPS[g][1]} | set(always)
    extra = [t for t in all_tools if t["function"]["name"] in want]
    return marked + extra, shown


def grouped_names() -> set[str]:
    return set(CORE) | {n for _, names, _ in GROUPS.values() for n in names}


def tokens(tools: list[dict]) -> int:
    """A rough count of what a tool list costs (about four characters to a token)."""
    return len(json.dumps([t.get("function", t) for t in tools])) // 4
