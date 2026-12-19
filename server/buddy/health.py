"""Buddy's own check-up: "check yourself". Reads what's already known (no Claude, no tokens), one line per thing,
and only the problems in detail. The facts come in as plain values so it's easy to test."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Finding:
    name: str
    ok: bool
    detail: str = ""     # said only when it isn't ok


def check(*, claude: dict, groq: dict, eleven: dict, desk_units: int, disk_free_gb: float | None,
          internet: bool | None, inbox: str = "", spend_gbp_today: float | None = None, daily_cap_gbp: float | None = None) -> list[Finding]:
    out: list[Finding] = []
    if internet is False:
        out.append(Finding("the internet", False, "I can't reach the internet, so only the built-in answers will work"))
    if not claude.get("key"):
        out.append(Finding("Claude", False, "there's no Claude key, so I can't answer questions"))
    elif claude.get("paused_for"):
        out.append(Finding("Claude", False, f"Claude is paused for {claude['paused_for'] // 60 + 1} more minutes: {claude.get('last_error', '')[:80]}".rstrip(": ")))
    elif claude.get("last_error"):
        err = str(claude["last_error"])
        out.append(Finding("Claude", False, "Claude's credit has run out, so you'll need to top it up" if "credit" in err.lower()
                           else f"Claude's last answer failed: {err[:80]}"))
    else:
        out.append(Finding("Claude", True))
    if groq.get("key") and not groq.get("ready"):
        out.append(Finding("Groq", False, "the Groq helper isn't answering, so small talk goes to Claude"))
    else:
        out.append(Finding("Groq", True))
    status, limit, used = eleven.get("status"), eleven.get("limit"), eleven.get("used")
    if status in (401, 403):
        out.append(Finding("the voice", False, "ElevenLabs won't accept the key, so I'm on the offline voice"))
    elif limit and used is not None and used >= limit:
        out.append(Finding("the voice", False, "this month's ElevenLabs voice characters are used up"))
    elif limit and used is not None and limit - used < 0.1 * limit:
        out.append(Finding("the voice", False, f"only {limit - used:,} voice characters are left this month"))
    else:
        out.append(Finding("the voice", True))
    out.append(Finding("the desk unit", desk_units > 0, "the desk unit isn't connected"))
    if disk_free_gb is not None:
        out.append(Finding("disk space", disk_free_gb >= 5, f"the Mac has only {disk_free_gb:.1f} GB free"))
    if inbox:
        out.append(Finding("your inbox", False, inbox))
    if spend_gbp_today is not None and daily_cap_gbp and spend_gbp_today > daily_cap_gbp:
        out.append(Finding("cost", False, f"I've spent about £{spend_gbp_today:.2f} today, over the £{daily_cap_gbp:.2f} you set"))
    return out


def spoken(findings: list[Finding]) -> str:
    bad = [f for f in findings if not f.ok]
    if not bad:
        return "All good: " + ", ".join(f.name for f in findings) + " are fine."
    said = "; ".join(f.detail[:1].upper() + f.detail[1:] for f in bad) + "."
    fine = [f.name for f in findings if f.ok]
    return said + (" Fine: " + ", ".join(fine) + "." if fine else "")
