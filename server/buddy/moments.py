"""The morning and evening moments: one short, data-first rundown, said once, never talking over anything.

It's put together from what Buddy already knows (weather, alarms, homework, AI news, what's changed): no Claude, so it
costs nothing, and the voice only spends credits if it's said aloud. The unprompted one is skipped when the month's
voice credits are running low."""
from __future__ import annotations

LOW_VOICE_SHARE = 0.25     # under a quarter of the month's voice left: stay quiet unless asked


def voice_ok(limit: int | None, used: int | None) -> bool:
    if not limit or used is None:
        return True            # unknown (or the offline voice): nothing to protect
    return (limit - used) / limit >= LOW_VOICE_SHARE


def build(kind: str, *, weather: str = "", alarms: list[str] | None = None, homework: list[str] | None = None,
          ai_news: str = "", changed: str = "", name: str = "") -> str:
    """kind: "morning" or "evening". Empty parts are left out; nothing to say gives "" (so nothing is said)."""
    parts: list[str] = []
    if kind == "morning":
        if weather:
            parts.append(weather.strip())
        if alarms:
            parts.append("Today: " + _list(alarms) + ".")
        if homework:
            parts.append("Homework due: " + _list(homework) + ".")
    else:
        if homework:
            parts.append("For tomorrow: " + _list(homework) + ".")
        if alarms:
            parts.append("Tomorrow: " + _list(alarms) + ".")
    if changed:
        parts.append(changed.strip())
    if ai_news:
        parts.append(ai_news.strip())
    if not parts:
        return ""
    lead = ("Morning" if kind == "morning" else "Evening") + (f", {name}." if name else ".")
    return " ".join([lead] + parts)


INTRO = "By the way, I've got something to tell you."


def unprompted(text: str) -> str:
    """The evening rundown said on Buddy's own: it starts by saying why it's talking (20 Dec 2026), instead of
    "Evening." out of nowhere."""
    if not text:
        return text
    if text.startswith(("Evening", "Morning")) and ". " in text:
        text = text.split(". ", 1)[1]
    return f"{INTRO} {text}"


def _list(items: list[str]) -> str:
    items = [i.strip().rstrip(".") for i in items if i and i.strip()][:5]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]
