"""Plan S phase 5: the black box (turns.py): every answered turn, why it went that way, and a 👎 that files itself."""
from __future__ import annotations

import asyncio
import json
import time

from fastapi.testclient import TestClient

from buddy import turns
from buddy.checkup import Checkup
from buddy.main import create_app


def run(c):
    return asyncio.run(c)


def book(tmp_path, settings=None):
    cu = Checkup(settings) if settings is not None else None
    return turns.TurnBook(tmp_path / "turns.jsonl", cu)


def test_the_reason_is_in_plain_words():
    assert "Claude answered" in turns.explain("llm", tools=["get_weather"]) and "get_weather" in turns.explain("llm", tools=["get_weather"])
    assert "web 2 times" in turns.explain("llm", searched=[("a", "x"), ("b", "y")]).replace("searching the ", "")
    assert "Groq" in turns.explain("smalltalk")
    assert "built-in rule ('alarm')" in turns.explain("alarm") and "no model was needed" in turns.explain("alarm")
    assert "reworded" in turns.explain("weather", "groq/x")
    assert "sorry" in turns.explain("error")


def test_a_turn_is_kept_and_found_again_after_a_restart(tmp_path):
    b = book(tmp_path)
    r = b.add(session="s1", heard="what is the capital of Australia", said="Canberra.", intent="llm", model="claude-haiku-5-5",
              conf=0.93, speaker="Wells", tools=[])
    again = turns.TurnBook(tmp_path / "turns.jsonl")
    got = again.get(r["id"])
    assert got["heard"] == "what is the capital of Australia" and got["conf"] == 0.93 and got["route"] == "llm"
    assert again.recent(5)[0]["id"] == r["id"]


def test_old_turns_and_extra_turns_are_dropped(tmp_path, monkeypatch):
    b = book(tmp_path)
    b.add(session="s", heard="old", said="x", intent="time", now=time.time() - 20 * 86400)
    b.add(session="s", heard="new", said="y", intent="time")
    again = turns.TurnBook(tmp_path / "turns.jsonl")
    assert [r["heard"] for r in again.recent(10)] == ["new"]
    monkeypatch.setattr(turns, "MAX_ROWS", 3)
    for i in range(6):
        b.add(session="s", heard=f"t{i}", said="z", intent="time")
    assert len(b.recent(100)) == 3


def test_a_secret_turn_is_never_written(tmp_path):
    b = book(tmp_path)
    r = b.add(session="s", heard="the password is hunter2", said="ok", intent="wifi_pass", hidden=True)
    assert "hunter2" not in (tmp_path / "turns.jsonl").read_text() and r["heard"] == "(hidden)"


def test_the_timer_numbers_are_attached_afterwards(tmp_path):
    b = book(tmp_path)
    r = b.add(session="s", heard="hi", said="hello", intent="smalltalk", stt_ms=120, brain_ms=400)
    b.attach_steps(r["id"], {"wait": 450, "ears": 120, "total": 900, "voice": 300, "haiku": None})
    st = b.get(r["id"])["steps"]
    assert st["total"] == 900 and st["ears"] == 120 and "haiku" not in st and st["stt"] == 120
    b.attach_steps("nope", {"total": 1})  # an unknown turn: nothing happens


def test_a_thumbs_down_files_one_line_in_the_check_up_with_what_a_fix_needs(settings, tmp_path):
    settings.update({"checkup_file": str(tmp_path / "check-up.md")})
    b = book(tmp_path, settings)
    r = b.add(session="s", heard="play epic", said="Playing Ethic.", intent="music", conf=0.62, speaker="Kitchen person",
              notes=['Heard "play ethic", took it as "play Epic".'])
    b.attach_steps(r["id"], {"total": 1800})
    b.thumbs(r["id"], "down", note="it played the wrong thing")
    b.thumbs(r["id"], "down")  # pressed twice: filed once
    notes = Checkup(settings).notes()
    assert len(notes) == 1
    for must in (r["id"], "play epic", "62% sure", "music", "Playing Ethic", "1800 ms", "took it as", "wrong thing", "/turns"):
        assert must in notes[0]
    assert b.get(r["id"])["thumbs"] == "down"
    assert [x["id"] for x in b.recent(10, only_down=True)] == [r["id"]]


def test_thumbs_up_and_bad_input(settings, tmp_path):
    settings.update({"checkup_file": str(tmp_path / "check-up.md")})
    b = book(tmp_path, settings)
    r = b.add(session="s", heard="hi", said="hello", intent="smalltalk")
    assert b.thumbs(r["id"], "up")["thumbs"] == "up" and Checkup(settings).notes() == []
    assert b.thumbs("nope", "down") is None


# ---------- through the app ----------
def app_and_hub(settings):
    app = create_app(settings=settings)
    return app, [c for c in app.routes if getattr(c, "path", "") == "/turns"]


def test_the_page_and_api(settings, tmp_path):
    settings.update({"checkup_file": str(tmp_path / "check-up.md")})
    app = create_app(settings=settings)
    c = TestClient(app)
    assert c.get("/turns").status_code == 200
    assert c.get("/api/turns").json()["turns"] == []
    assert c.post("/api/turns/nope/thumbs", json={"which": "down"}).status_code == 404
    assert c.post("/api/turns/nope/thumbs", json={"which": "sideways"}).status_code in (400, 404)


def test_a_real_turn_through_the_hub_lands_in_the_black_box(settings, tmp_path):
    from buddy.brain import Reply
    from tests.test_quiet_wake import setup
    settings.update({"checkup_file": str(tmp_path / "check-up.md")})
    hub, s, ws, spoken = setup(settings, "")

    async def handle(text, conv, ctx=None):
        ctx["tools"] = ["get_weather"]
        return Reply("It's 12 degrees.", intent="llm", model="claude-haiku-5-5")
    hub.brain.handle = handle
    s.heard_conf = 0.81
    run(hub.respond(s, "what's the weather like"))
    rows = hub.turns.recent(5)
    assert len(rows) == 1
    r = rows[0]
    assert r["heard"] == "what's the weather like" and r["said"] == "It's 12 degrees." and r["conf"] == 0.81
    assert r["route"] == "llm" and "get_weather" in r["why"] and r["model"] == "claude-haiku-5-5"
    assert r["steps"].get("brain") is not None
