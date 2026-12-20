"""Journeys: how long it takes to get somewhere, the route, when to leave, and Google Maps on the Mac.

Dec 2026, asked for by voice: Google Maps, how long things take, and planning journeys.
Google's own journey API needs a card on file, so the timings come from free, keyless services, and Google Maps itself
is opened on the Mac for the map:

* public transport, walking and cycling in and around London: TfL's Journey Planner (it covers National Rail too);
* driving (and anything TfL can't plan): OpenStreetMap's routing (OSRM);
* place names to places: OpenStreetMap's Nominatim (one request at a time, with a plain app name, as they ask).

Only the place names asked about and home's rough position (already used for the weather) leave the Mac.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import urllib.parse
from datetime import datetime

import httpx

log = logging.getLogger("buddy.travel")

NOMINATIM = "https://nominatim.openstreetmap.org/search"
TFL = "https://api.tfl.gov.uk/Journey/JourneyResults/{frm}/to/{to}"
OSRM = {"drive": "https://router.project-osrm.org/route/v1/driving/{a};{b}",
        "walk": "https://routing.openstreetmap.de/routed-foot/route/v1/foot/{a};{b}",
        "cycle": "https://routing.openstreetmap.de/routed-bike/route/v1/bike/{a};{b}"}
AGENT = "BuddyVoiceAssistant/2.0 (home voice assistant)"
TFL_MODES = {"transit": "tube,overground,elizabeth-line,dlr,national-rail,bus,tram,walking",
             "walk": "walking", "cycle": "cycle"}
MAPS_MODE = {"transit": "transit", "walk": "walking", "cycle": "bicycling", "drive": "driving"}
MODE_WORDS = {"transit": "by public transport", "walk": "on foot", "cycle": "by bike", "drive": "by car"}

# "the tube", "train", "bus" all mean public transport; "drive", "car", "taxi" mean the road.
_MODE = [("drive", r"\b(drive|driving|car|taxi|uber|by road)\b"), ("cycle", r"\b(cycl\w*|bike|biking)\b"),
         ("walk", r"\b(walk\w*|on foot)\b"), ("transit", r"\b(tube|train|bus|transport|underground|overground)\b")]


def mode_of(words: str, default: str = "transit") -> str:
    for mode, pat in _MODE:
        if re.search(pat, words or "", re.I):
            return mode
    return default


def minutes_words(mins: float) -> str:
    mins = int(round(mins))
    if mins < 60:
        return f"{mins} minute{'s' if mins != 1 else ''}"
    h, m = divmod(mins, 60)
    hours = f"{h} hour{'s' if h != 1 else ''}"
    return hours if not m else f"{hours} {m} minute{'s' if m != 1 else ''}"


def _clock(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%-I:%M %p").replace(":00 ", " ")
    except ValueError:
        return ""


class TravelError(Exception):
    pass


class Travel:
    def __init__(self, settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0),
                                                  headers={"User-Agent": AGENT})
        self._places: dict[str, tuple[float, dict]] = {}
        self._last_lookup = 0.0

    def home(self) -> dict:
        return {"name": "home", "lat": float(self.settings["latitude"]), "lon": float(self.settings["longitude"])}

    async def place(self, name: str) -> dict:
        """A place by name, near home first (Richmond, London), then anywhere in the UK."""
        key = (name or "").strip().lower()
        if not key:
            raise TravelError("say where")
        if key in ("home", "my house", "here", "my place"):
            return self.home()
        hit = self._places.get(key)
        if hit and time.time() - hit[0] < 7 * 86400:
            return hit[1]
        wait = 1.1 - (time.monotonic() - self._last_lookup)  # Nominatim's rule: one lookup a second at most
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_lookup = time.monotonic()
        h = self.home()
        params = {"q": name, "format": "json", "limit": 1, "countrycodes": "gb",
                  "viewbox": f"{h['lon'] - 0.6},{h['lat'] + 0.35},{h['lon'] + 0.6},{h['lat'] - 0.35}"}
        r = await self.client.get(NOMINATIM, params=params)
        r.raise_for_status()
        found = r.json()
        if not found:
            params.pop("viewbox")
            r = await self.client.get(NOMINATIM, params=params)
            r.raise_for_status()
            found = r.json()
        if not found:
            raise TravelError(f"I couldn't find {name}")
        f = found[0]
        place = {"name": (f.get("name") or f.get("display_name", name).split(",")[0]).strip() or name,
                 "lat": float(f["lat"]), "lon": float(f["lon"])}
        self._places[key] = (time.time(), place)
        return place

    async def _tfl(self, a: dict, b: dict, mode: str, when: datetime | None, arrive: bool) -> dict | None:
        params = {"mode": TFL_MODES.get(mode, TFL_MODES["transit"])}
        if when is not None:
            params.update({"date": when.strftime("%Y%m%d"), "time": when.strftime("%H%M"),
                           "timeIs": "Arriving" if arrive else "Departing"})
        url = TFL.format(frm=f"{a['lat']:.5f},{a['lon']:.5f}", to=f"{b['lat']:.5f},{b['lon']:.5f}")
        r = await self.client.get(url, params=params)
        if r.status_code != 200:
            return None
        journeys = (r.json() or {}).get("journeys") or []
        if not journeys:
            return None
        j = min(journeys, key=lambda x: x.get("duration", 1e9)) if not arrive else journeys[0]
        steps = []
        for leg in j.get("legs", []):
            how = (leg.get("mode") or {}).get("name", "")
            summary = ((leg.get("instruction") or {}).get("summary") or "").strip()
            if how == "walking" and int(leg.get("duration") or 0) <= 3:
                continue  # a minute's walk inside a station isn't worth saying
            if summary.lower().startswith("walk to walk inside"):
                continue
            # TfL writes some places in capitals ("Walk to 240 KEW ROAD, RICHMOND"): say them as names.
            steps.append(re.sub(r"\b[A-Z][A-Z' ]{3,}[A-Z]\b", lambda m: m.group(0).title(), summary))
        return {"minutes": int(j.get("duration") or 0), "leave": _clock(j.get("startDateTime", "")),
                "arrive": _clock(j.get("arrivalDateTime", "")), "steps": steps, "source": "TfL"}

    async def _osrm(self, a: dict, b: dict, mode: str) -> dict | None:
        url = OSRM.get(mode, OSRM["drive"]).format(a=f"{a['lon']:.5f},{a['lat']:.5f}", b=f"{b['lon']:.5f},{b['lat']:.5f}")
        r = await self.client.get(url, params={"overview": "false"})
        if r.status_code != 200:
            return None
        routes = (r.json() or {}).get("routes") or []
        if not routes:
            return None
        km = float(routes[0].get("distance", 0)) / 1000
        return {"minutes": float(routes[0].get("duration", 0)) / 60, "miles": round(km * 0.621, 1), "steps": [],
                "source": "OpenStreetMap", "traffic": mode == "drive"}

    async def journey(self, to: str, frm: str = "", mode: str = "transit", when: datetime | None = None,
                      arrive: bool = False) -> dict:
        a = await self.place(frm) if frm else self.home()
        b = await self.place(to)
        result = None
        if mode in ("transit", "walk", "cycle"):
            try:
                result = await self._tfl(a, b, mode, when, arrive)
            except (httpx.HTTPError, ValueError) as e:
                log.info("TfL journey failed: %s", e)
        if result is None and mode != "transit":
            try:
                result = await self._osrm(a, b, mode)
            except (httpx.HTTPError, ValueError) as e:
                log.info("route lookup failed: %s", e)
        if result is None:
            raise TravelError(f"I couldn't plan that journey to {b['name']}")
        result.update({"from": a["name"], "to": b["name"], "mode": mode, "maps": self.maps_link(b, a, mode)})
        return result

    @staticmethod
    def maps_link(to: dict, frm: dict | None = None, mode: str = "transit") -> str:
        q = {"api": "1", "destination": f"{to['lat']},{to['lon']}", "travelmode": MAPS_MODE.get(mode, "transit")}
        if frm is not None:
            q["origin"] = f"{frm['lat']},{frm['lon']}"
        return "https://www.google.com/maps/dir/?" + urllib.parse.urlencode(q)

    @staticmethod
    def say(j: dict, detail: bool = False) -> str:
        """In a sentence or two, for speaking."""
        how = MODE_WORDS.get(j.get("mode", ""), "")
        line = f"{j['to']} is about {minutes_words(j['minutes'])} {how} from {'home' if j['from'] == 'home' else j['from']}"
        if j.get("miles"):
            line += f", {j['miles']} miles"
        line += "."
        if j.get("traffic"):
            line += " That's without traffic."
        if j.get("leave") and j.get("arrive"):
            line += f" Leave at {j['leave']} and you're there at {j['arrive']}."
        steps = j.get("steps") or []
        if steps:
            shown = steps if detail else steps[:3]
            line += " " + ", then ".join(s.rstrip(".") for s in shown) + "."
        return line
