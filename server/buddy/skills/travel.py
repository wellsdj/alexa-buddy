"""Journeys and stocks, by voice (asked for in Dec 2026). The fetching is in buddy/travel.py and buddy/stocks.py."""
from __future__ import annotations

import logging
from datetime import datetime

import httpx

from .. import intents, mac
from ..stocks import StockError, Stocks
from ..travel import Travel, TravelError, mode_of
from .base import Reply

log = logging.getLogger("buddy.travel")


class TravelSkill:
    TOOLS = [
        {"type": "function", "function": {
            "name": "journey", "description": (
                "How long it takes to get somewhere, the route, and when to leave (TfL for public transport, walking "
                "and cycling around London and on National Rail; OpenStreetMap for driving). Can plan for a time: "
                "leave at, or arrive by. show_map opens Google Maps directions on their Mac. From home unless "
                "another start is given."),
            "parameters": {"type": "object", "properties": {
                "to": {"type": "string", "description": "where to, e.g. 'Kew Gardens', 'Oxford Circus', 'Brighton'"},
                "from": {"type": "string", "description": "where from; empty = home"},
                "mode": {"type": "string", "enum": ["transit", "walk", "cycle", "drive"]},
                "time": {"type": "string", "description": "HH:MM 24h, if they gave one"},
                "date": {"type": "string", "description": "YYYY-MM-DD, if not today"},
                "arrive": {"type": "boolean", "description": "true: the time is when to get there"},
                "detail": {"type": "boolean", "description": "every step of the route"},
                "show_map": {"type": "boolean", "description": "also open Google Maps on the Mac"}},
                "required": ["to"]}}},
        {"type": "function", "function": {
            "name": "stocks", "description": (
                "Share prices and their stock watch list: price (any company, index or crypto by name or ticker), "
                "add / remove to the list, or list (how the watched ones are doing). Say the numbers only: never "
                "advise buying or selling."),
            "parameters": {"type": "object", "properties": {
                "action": {"type": "string", "enum": ["price", "add", "remove", "list"]},
                "name": {"type": "string", "description": "company, index or ticker, e.g. 'Apple', 'FTSE 100'"}},
                "required": ["action"]}}},
    ]

    @property
    def travel(self) -> Travel:
        if getattr(self, "_travel", None) is None:
            self._travel = Travel(self.settings)
        return self._travel

    @property
    def stocks_board(self) -> Stocks:
        if getattr(self, "_stocks", None) is None:
            self._stocks = Stocks(self.settings.data_dir)
        return self._stocks

    async def _open_map(self, link: str) -> str:
        try:
            return await mac.do("open_website", link, runner=getattr(self, "mac_runner", None))
        except Exception as e:  # noqa: BLE001 - the timing is the main thing
            log.info("opening the map failed: %s", e)
            return "The Mac wouldn't open the map."

    async def tool_journey(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        when = None
        if a.get("time"):
            try:
                day = datetime.strptime(a["date"], "%Y-%m-%d").date() if a.get("date") else self.now().date()
                hh, mm = str(a["time"]).split(":")[:2]
                when = datetime(day.year, day.month, day.day, int(hh), int(mm))
            except (ValueError, TypeError):
                when = None
        try:
            j = await self.travel.journey(str(a.get("to") or ""), str(a.get("from") or ""),
                                          str(a.get("mode") or "transit"), when, bool(a.get("arrive")))
        except TravelError as e:
            return f"error: {e}", "", []
        except httpx.HTTPError as e:
            return f"error: the journey planner didn't answer ({e.__class__.__name__})", "", []
        said = self.travel.say(j, detail=bool(a.get("detail")))
        if a.get("show_map"):
            said += " " + await self._open_map(j["maps"])
        return said, "", []

    async def tool_stocks(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        b, act, name = self.stocks_board, a.get("action"), str(a.get("name") or "")
        try:
            if act == "list":
                return await b.rundown(), "", []
            if act == "add":
                q = await b.add(name)
                if q.get("already"):
                    return f"{q['name']} is already on your list. {b.say(q)}", "", []
                return f"Added {q['name']} to your stocks. {b.say(q)}", "", []
            if act == "remove":
                gone = b.remove(name)
                return (f"Taken {gone['name']} off your stocks." if gone else f"{name} isn't on your list."), "", []
            return b.say(await b.quote(name)), "", []
        except StockError as e:
            return f"error: {e}", "", []
        except httpx.HTTPError as e:
            return f"error: prices didn't load ({e.__class__.__name__})", "", []

    # ---- quick commands (no Claude needed) ----
    async def intent_journey(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        a = it.args
        said, _, _ = await self.tool_journey({"to": a.get("to", ""), "mode": mode_of(a.get("how", "")),
                                              "show_map": bool(a.get("map"))}, conv, ctx)
        if said.startswith("error:"):
            return Reply("Sorry, " + said[6:].strip() + ".", intent="journey")
        return Reply(said, intent="journey")

    async def intent_stocks(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        said, _, _ = await self.tool_stocks(it.args, conv, ctx)
        if said.startswith("error:"):
            return Reply("Sorry, " + said[6:].strip() + ".", intent="stocks")
        return Reply(said, intent="stocks")

