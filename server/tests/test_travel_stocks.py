"""Journeys, Google Maps and stocks (asked for by voice, Dec 2026). Nothing here reaches the internet: every service
is a pretend one with the answers the real ones gave when this was written."""
import asyncio
import json
from datetime import datetime

import httpx
import pytest

from buddy import intents, macmedia
from buddy.brain import Conversation
from buddy.stocks import Stocks, tidy_name
from buddy.travel import Travel, minutes_words, mode_of
from tests.test_claude import make_brain

NOW = datetime(2026, 12, 20, 10, 0)


def run(coro):
    return asyncio.run(coro)


PLACES = {"kew gardens": {"name": "Royal Botanic Gardens, Kew", "lat": "51.4781974", "lon": "-0.2968861"},
          "oxford circus": {"name": "Oxford Circus", "lat": "51.5154418", "lon": "-0.1419563"},
          "brighton": {"name": "Brighton", "lat": "50.8214626", "lon": "-0.1400561"}}

TFL = {"journeys": [{
    "duration": 49, "startDateTime": "2026-12-20T10:59:00", "arrivalDateTime": "2026-12-20T11:48:00",
    "legs": [{"mode": {"name": "walking"}, "duration": 7, "instruction": {"summary": "Walk to Richmond Station"}},
             {"mode": {"name": "national-rail"}, "duration": 17,
              "instruction": {"summary": "South Western Railway to Vauxhall"}},
             {"mode": {"name": "walking"}, "duration": 2, "instruction": {"summary": "Walk to Vauxhall"}},
             {"mode": {"name": "tube"}, "duration": 7, "instruction": {"summary": "Victoria line to Oxford Circus"}},
             {"mode": {"name": "walking"}, "duration": 7, "instruction": {"summary": "Walk to 240 KEW ROAD, RICHMOND"}}]}]}

CHART = {"AAPL": {"symbol": "AAPL", "currency": "USD", "regularMarketPrice": 337.76, "chartPreviousClose": 328.9,
                  "longName": "Apple Inc.", "instrumentType": "EQUITY"},
         "RR.L": {"symbol": "RR.L", "currency": "GBp", "regularMarketPrice": 1426.0, "chartPreviousClose": 1416.0,
                  "longName": "ROLLS-ROYCE HOLDINGS PLC ORD SH", "instrumentType": "EQUITY"},
         "^FTSE": {"symbol": "^FTSE", "currency": "GBP", "regularMarketPrice": 10684.84,
                   "chartPreviousClose": 10600.0, "shortName": "FTSE 100", "instrumentType": "INDEX"}}
SEARCH = {"apple": [{"symbol": "AAPL", "quoteType": "EQUITY", "exchange": "NMS"}],
          "rolls royce": [{"symbol": "RYCEY", "quoteType": "EQUITY", "exchange": "OQX"},
                          {"symbol": "RR.L", "quoteType": "EQUITY", "exchange": "LSE"}]}


class Net:
    """The pretend internet: TfL, OpenStreetMap and Yahoo Finance."""

    def __init__(self):
        self.asked = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.asked.append(url)
        q = dict(request.url.params)
        if "nominatim" in url:
            hit = PLACES.get(q["q"].lower())
            return httpx.Response(200, json=[hit] if hit else [])
        if "api.tfl.gov.uk" in url:
            return httpx.Response(200, json=TFL)
        if "project-osrm" in url or "routing.openstreetmap" in url:
            return httpx.Response(200, json={"code": "Ok", "routes": [{"duration": 5340.0, "distance": 113100.0}]})
        if "finance/search" in url:
            return httpx.Response(200, json={"quotes": SEARCH.get(q["q"].lower(), [])})
        if "finance/chart" in url:
            sym = request.url.path.rsplit("/", 1)[1]
            meta = CHART.get(sym)
            if not meta:
                return httpx.Response(404, json={"chart": {"result": None}})
            return httpx.Response(200, json={"chart": {"result": [{"meta": meta}]}})
        return httpx.Response(404)


@pytest.fixture
def net():
    return Net()


def travel(settings, net):
    t = Travel(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(net)))
    t._last_lookup = -10.0
    return t


# ---------- journeys ----------
def test_a_journey_by_tube_and_train_says_how_long_when_to_leave_and_the_way(settings, net):
    t = travel(settings, net)
    j = run(t.journey("Oxford Circus"))
    said = Travel.say(j)
    assert said.startswith("Oxford Circus is about 49 minutes by public transport from home.")
    assert "Leave at 10:59 AM and you're there at 11:48 AM" in said
    assert "South Western Railway to Vauxhall" in said and "Walk to Vauxhall" not in said  # a 2 minute walk isn't said
    assert "google.com/maps/dir" in j["maps"] and "travelmode=transit" in j["maps"]
    # Only the place name and home's rough position (already used for the weather) were sent anywhere.
    assert all("wells" not in u.lower() for u in net.asked)


def test_capital_letters_from_tfl_are_said_as_names(settings, net):
    j = run(travel(settings, net).journey("Oxford Circus"))
    assert "Walk to 240 Kew Road, Richmond" in Travel.say(j, detail=True)


def test_driving_uses_the_road_planner_and_says_traffic_isnt_counted(settings, net):
    j = run(travel(settings, net).journey("Brighton", mode="drive"))
    said = Travel.say(j)
    assert said == "Brighton is about 1 hour 29 minutes by car from home, 70.2 miles. That's without traffic."
    assert not any("tfl" in u for u in net.asked)


def test_a_place_that_cant_be_found_says_so(settings, net):
    from buddy.travel import TravelError
    with pytest.raises(TravelError):
        run(travel(settings, net).journey("Nowhereville On Sea"))


def test_spoken_ways_of_travelling():
    assert mode_of("how long to drive to brighton") == "drive"
    assert mode_of("walk to the station") == "walk"
    assert mode_of("by bike") == "cycle"
    assert mode_of("get to oxford circus") == "transit"
    assert minutes_words(61) == "1 hour 1 minute" and minutes_words(120) == "2 hours" and minutes_words(1) == "1 minute"


@pytest.mark.parametrize("said, to, how", [
    ("how long does it take to get to kew gardens", "kew gardens", "transit"),
    ("how long to walk to richmond station", "richmond station", "walk"),
    ("how do i get to oxford circus", "oxford circus", "transit"),
    ("how long will it take to drive to brighton", "brighton", "drive"),
])
def test_journey_questions_are_understood_without_claude(said, to, how):
    it = intents.match(said, NOW)
    assert it.name == "journey" and it.args["to"] == to and mode_of(it.args["how"]) == how


def test_open_google_maps_opens_the_directions_on_the_mac(settings, apis, claude, net):
    brain = make_brain(settings, apis, claude)
    brain._travel = travel(settings, net)
    opened = []

    async def runner(args):
        opened.append(args)
        return 0, ""
    brain.mac_runner = runner
    reply = run(brain.handle("open google maps to brighton", Conversation()))
    assert opened and opened[0][0] == "/usr/bin/open" and "google.com/maps/dir" in opened[0][1]
    assert "It's up on your Mac." in reply.text and not claude.requests


@pytest.mark.parametrize("said", ["how long is the film", "how long does it take to bake a cake",
                                  "add milk to my list", "how long is the walk"])
def test_other_how_longs_are_not_journeys(said):
    it = intents.match(said, NOW)
    assert it is None or it.name != "journey"


# ---------- stocks ----------
def stocks(tmp_path, net):
    return Stocks(tmp_path, client=httpx.AsyncClient(transport=httpx.MockTransport(net)))


def test_a_price_is_said_plainly_with_the_day_change(tmp_path, net):
    b = stocks(tmp_path, net)
    assert Stocks.say(run(b.quote("apple"))) == "Apple is at 337.76 dollars, up 2.7 percent on the day."
    assert Stocks.say(run(b.quote("FTSE 100"))) == "FTSE 100 is at 10,685 points, up 0.8 percent on the day."


def test_a_london_share_is_said_in_pounds_not_pence_and_picks_the_main_listing(tmp_path, net):
    q = run(stocks(tmp_path, net).quote("rolls royce"))
    assert q["symbol"] == "RR.L"  # not the over-the-counter copy in America
    assert Stocks.say(q) == "Rolls-Royce is at 14.26 pounds, up 0.7 percent on the day."


def test_the_watch_list_is_kept_and_read_back(tmp_path, net):
    b = stocks(tmp_path, net)
    run(b.add("apple"))
    assert run(b.add("apple")).get("already")
    run(b.add("rolls royce"))
    assert [x["symbol"] for x in b.watching()] == ["AAPL", "RR.L"]
    said = run(b.rundown())
    assert "Apple is at 337.76 dollars" in said and "Rolls-Royce is at 14.26 pounds" in said
    assert b.remove("apple")["symbol"] == "AAPL" and [x["symbol"] for x in b.watching()] == ["RR.L"]
    assert json.loads((tmp_path / "stocks.json").read_text())["watch"][0]["symbol"] == "RR.L"


def test_an_empty_list_says_how_to_start_one(tmp_path, net):
    assert "add Apple to my stocks" in run(stocks(tmp_path, net).rundown())


def test_names_are_tidied_for_speaking():
    assert tidy_name("TESCO  ORD 6 1/3P") == "Tesco"
    assert tidy_name("Apple Inc.") == "Apple" and tidy_name("Bitcoin USD") == "Bitcoin"
    assert tidy_name("FTSE 100") == "FTSE 100" and tidy_name("BP PLC") == "BP"


@pytest.mark.parametrize("said, action, name", [
    ("how are my stocks", "list", None),
    ("add apple to my stocks", "add", "apple"),
    ("take apple off my stocks", "remove", "apple"),
    ("what's the ftse at", "price", "ftse"),
    ("what's the apple share price", "price", "apple"),
])
def test_stock_questions_are_understood_without_claude(said, action, name):
    it = intents.match(said, NOW)
    assert it.name == "stocks" and it.args["action"] == action and it.args.get("name") == name


def test_stocks_by_voice_end_to_end(settings, apis, claude, net):
    brain = make_brain(settings, apis, claude)
    brain._stocks = stocks(settings.data_dir, net)
    assert "Added Apple to your stocks" in run(brain.handle("add apple to my stocks", Conversation())).text
    assert "Apple is at" in run(brain.handle("how are my stocks", Conversation())).text
    assert not claude.requests


def test_the_tools_are_in_a_group_claude_can_find():
    from buddy import toolkit
    assert "travel" in toolkit.groups_for("how long to get to brighton by train", [])
    assert "travel" in toolkit.groups_for("how are the shares doing", [])
    assert {"journey", "stocks"} <= toolkit.grouped_names()


# ---------- a video playing on the Mac ----------
PMSET = """Listed by owning process:
   pid 4530(Amphetamine): [0x0] 184:00:23 PreventUserIdleDisplaySleep named: "Amphetamine (Single-Use - Display)"
   pid 38777(caffeinate): [0x1] 14:35:25 PreventUserIdleSystemSleep named: "caffeinate command-line tool"
"""


def test_keep_awake_apps_are_not_a_video():
    assert macmedia.video_in(PMSET) == ""


@pytest.mark.parametrize("line, who", [
    ('   pid 811(Google Chrome Helper): [0x2] 00:01:02 PreventUserIdleDisplaySleep named: "Video Wake Lock"',
     "Google Chrome Helper"),
    ('   pid 90(Safari): [0x3] 00:03:00 PreventUserIdleDisplaySleep named: "WebKit Media Playback"', "Safari"),
    ('   pid 77(IINA): [0x4] 00:20:00 PreventUserIdleDisplaySleep named: "IINA is playing video"', "IINA"),
])
def test_a_playing_video_is_noticed(line, who):
    assert macmedia.video_in(PMSET + line + "\n") == who


def test_a_video_call_is_not_treated_as_a_film():
    zoom = '   pid 5(zoom.us): [0x5] 00:10:00 PreventUserIdleDisplaySleep named: "Zoom video call"'
    assert macmedia.video_in(zoom) == ""


def test_a_video_on_the_mac_makes_buddy_careful(settings):
    from buddy.wakeguard import Guard
    t = [1000.0]
    g = Guard(settings, clock=lambda: t[0])
    assert not g.mood().strict
    g.mac_video("Google Chrome Helper")
    m = g.mood()
    assert m.strict and "the Mac is playing a video" in m.why
    t[0] += 60
    g.mac_video("")
    assert not g.mood().strict  # it stopped: back to normal once the hold is over


def test_checking_the_mac_uses_pmset_only():
    seen = []

    async def runner(args):
        seen.append(args)
        return 0, PMSET
    assert run(macmedia.playing(runner)) == "" and seen == [["/usr/bin/pmset", "-g", "assertions"]]
