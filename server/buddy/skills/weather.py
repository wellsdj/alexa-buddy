"""The weather (fetching and wording are in buddy/weather.py)."""
from __future__ import annotations

import re
import time
from datetime import datetime

from .. import intents
from ..alarms import DAY_NAMES
from ..weather import WMO
from .base import Reply


class WeatherSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "get_weather", "description": "Weather for any place (default: the user's home): any day up to 10 days "
                                                  "ahead, a range of days, or the past 7 days. Wind is only said if 'when' "
                                                  "mentions wind; cloud cover if it mentions cloud.",
            "parameters": {"type": "object", "properties": {
                "place": {"type": "string", "description": "town or city, e.g. 'Paris' or 'Manchester'; empty = home"},
                "when": {"type": "string", "description": "e.g. 'today', 'tomorrow', 'friday', 'the weekend', "
                                                          "'in 5 days', 'this week', 'next 10 days', 'yesterday', 'last week', "
                                                          "YYYY-MM-DD; add 'wind' or 'cloud' if asked about them"}}}}},
    ]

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

    async def tool_get_weather(self, a: dict, conv: Conversation, ctx: dict) -> tuple[str, str, list]:
        when = a.get("when") or a.get("day") or "today"
        return await self.weather.report(a.get("place", ""), when), "", []

    async def intent_weather(self, it: intents.Intent, conv: Conversation, ctx: dict) -> Reply | None:
        a = it.args
        n = it.name
        when, place = a.get("when", a.get("day", "today")), a.get("place", "")
        at, ready = self.weather_ready
        other_day = re.search(r"\b(tomorrow|tonight|week|weekend|monday|tuesday|wednesday|thursday|friday|"
                              r"saturday|sunday|next|later|days?|yesterday|last|ago|past|was|were|wind|windy|"
                              r"gusts?|breezy|cloud|cloudy|clouds|overcast)\b", str(when or "").lower())
        if ready and not place and not other_day and time.time() - at < 2 * 3600:
            return Reply(ready, intent=n)
        return Reply(await self.weather.report(place, when), intent=n)
