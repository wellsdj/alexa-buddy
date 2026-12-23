"""23 Dec 2026: "researching places is not the best. Make it use Google Maps". """
import asyncio
import json

import httpx
import pytest

from buddy import places
from buddy.brain import Conversation
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_llm_brain import make_brain


@pytest.mark.parametrize("q", ["best crazy golf central London 12 holes or more 2026", "cheap pizza restaurant near Richmond", "things to do in Bath with an aunt",
                               "nearest climbing wall", "quiet cafe to study Kew", "good barber Twickenham reviews", "days out near London"])
def test_somewhere_to_go_uses_the_place_finder(q):
    assert places.is_place(q)


@pytest.mark.parametrize("q", ["who won the golf in Augusta", "Arsenal score", "latest AI news", "Tesla share price", "history of London Zoo",
                               "how do you make pizza dough", "population of Peru", "Premier League results at Emirates", "best laptop for coding"])
def test_other_look_ups_stay_quick(q):
    assert not places.is_place(q)


def maps(seen, code=200):
    def handler(req):
        seen.append((req, json.loads(req.content)))
        if code != 200:
            return httpx.Response(code, json={"error": {"message": "no"}})
        return httpx.Response(200, json={"summary": "Fun Golf has 18 holes [0].", "places": [
            {"id": "x", "attribution": {"title": "Fun Golf", "url": "https://maps.google.com/?cid=1"}, "googleMapsLinks": {"placeUrl": "https://maps.google.com/?cid=1"}}]})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def ask(settings, apis, claude, seen, code=200, key="test-key", said=None):
    settings.set_secret("GOOGLE_MAPS_KEY", key)
    brain = make_brain(settings, apis, claude)
    brain.places = places.Places(settings, maps(seen, code))
    claude.script = [claude_message(claude_tool("web_search", {"query": "best crazy golf central London"})),
                     claude_message(claude_text("Fun Golf, 18 holes, 4.7 from 3,000.")), claude_message(claude_text("Fun Golf in Holborn."))]
    ctx = {"speaker": "wells"}
    if said is not None:
        async def say(line):
            said.append(line)
        ctx["say"] = say
    reply = asyncio.run(brain.handle("find a crazy golf place in central London for me and my auntie Prudence", Conversation(), ctx))
    return reply, ctx, claude


def test_maps_first_then_compared(settings, apis, claude):
    seen = []
    reply, ctx, claude = ask(settings, apis, claude, seen)
    assert len(seen) == 2 and str(seen[0][0].url) == places.URL and seen[0][0].headers["x-goog-api-key"] == "test-key"
    search = claude.requests[1]
    assert "Fun Golf has 18 holes" in str(search["messages"]) and "at least five places" in str(search["messages"])
    assert search["tools"][0]["max_uses"] == 3  # (six cost 22 cents and took 21 s)
    assert reply.text == "Fun Golf in Holborn." and ctx["sources"] == [{"title": "Fun Golf", "url": "https://maps.google.com/?cid=1"}]


def test_google_gets_the_search_and_nothing_about_him(settings, apis, claude):
    seen = []
    ask(settings, apis, claude, seen)
    sent = json.dumps([b for _, b in seen])
    assert "crazy golf" in sent and "Prudence" not in sent and "auntie" not in sent and "locationBias" not in sent
    assert str(settings["latitude"]) not in sent


@pytest.mark.parametrize("key,code,calls", [("", 200, 0), ("k", 429, 2), ("k", 403, 2)])
def test_without_maps_it_still_compares_from_the_web(settings, apis, claude, key, code, calls):
    seen = []
    reply, ctx, claude = ask(settings, apis, claude, seen, code, key)
    assert len(seen) == calls and reply.text == "Fun Golf in Holborn." and not ctx["sources"]
    assert "at least five places" in str(claude.requests[1]["messages"]) and "<maps>" not in str(claude.requests[1]["messages"])


def test_it_says_where_it_comes_from_once(settings, apis, claude):
    said = []
    ask(settings, apis, claude, [], said=said)
    assert sum("Google Maps" in x for x in said) == 1
    assert places.Places(settings).disclosure() == ""  # remembered after a restart
    p = places.Places(settings)
    p.state["told"] -= places.TELL_AGAIN_S + 1
    assert "Google Maps" in p.disclosure()


def test_it_stops_before_the_free_limit(settings):
    import time
    settings.set_secret("GOOGLE_MAPS_KEY", "k")
    p = places.Places(settings)
    p.state = {"n": places.A_DAY, "day": time.strftime("%Y-%m-%d")}
    assert not p.ready()
    p.state["day"] = "2026-01-01"
    assert p.ready()


def test_a_long_one_says_its_still_going(settings, monkeypatch):
    monkeypatch.setattr(places, "STILL_S", 0.01)
    said = []

    async def say(x):
        said.append(x)

    async def search(q, **how):
        await asyncio.sleep(0.05)
        return "ok"
    assert asyncio.run(places.Places(settings).find("cafe", "cafe", search, say)) == ("ok", [])
    assert said == ["Still comparing a few."]


def test_the_black_box_keeps_the_sources(tmp_path):
    from buddy.turns import TurnBook
    row = TurnBook(tmp_path / "t.jsonl").add(session="s", heard="h", said="x", intent="llm", sources=[{"title": "A", "url": "https://maps.google.com/?cid=1"}])
    assert row["sources"][0]["title"] == "A"


def test_who_he_is_going_with_stays_here():
    assert places.for_google("things to do in Bath with my auntie, relaxed day out", "Sam") == "things to do in Bath, relaxed day out"
    assert places.for_google("Sam's favourite pizza near Kew with friends", "Sam") == "favourite pizza near Kew"
