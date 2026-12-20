"""The progress website reads its content from data, so adding a "next" is only text (and Buddy can do it by voice)."""
import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from buddy import intents
from buddy.brain import Conversation
from buddy.progress import ProgressBoard, split_title
from tests.test_claude import make_brain

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=ZoneInfo("Europe/London"))


def run(coro):
    return asyncio.run(coro)


def test_first_use_starts_from_the_seed_and_saves_a_private_file(tmp_path):
    d = ProgressBoard(tmp_path).public()
    assert d["version"] and d["shipped"] and d["next"] == [] and d["todo"] == []
    assert (tmp_path / "progress.json").exists()


def test_adding_a_next_item_shows_up_in_the_data(tmp_path):
    b = ProgressBoard(tmp_path)
    b.add("next", "A dishwasher timer", "Ask it to time the dishwasher", effect="Small and handy")
    n = b.public()["next"]
    assert n == [{"title": "A dishwasher timer", "text": "Ask it to time the dishwasher", "effect": "Small and handy", "no": "+"}]


def test_move_to_shipped_and_remove(tmp_path):
    b = ProgressBoard(tmp_path)
    b.add("next", "One"); b.add("next", "Two"); b.add("todo", "Paste a key")
    b.ship(1, no="1.5", tag="Done")
    d = b.public()
    assert [i["title"] for i in d["next"]] == ["Two"] and d["shipped"][-1]["title"] == "One" and d["shipped"][-1]["no"] == "1.5"
    b.remove("todo", 1)
    assert b.public()["todo"] == []
    with pytest.raises(ValueError):
        b.remove("next", 9)


def test_bad_input_and_a_full_list_are_refused(tmp_path):
    b = ProgressBoard(tmp_path)
    with pytest.raises(ValueError):
        b.add("next", "   ")
    with pytest.raises(ValueError):
        b.add("elsewhere", "x")
    for i in range(40):
        b.add("next", f"item {i}")
    with pytest.raises(ValueError):
        b.add("next", "one too many")


def test_a_spoken_idea_is_split_into_a_title_and_the_rest():
    assert split_title("a dishwasher timer") == ("A dishwasher timer", "")
    t, rest = split_title("a dishwasher timer. It should ask me which one and count down")
    assert t == "A dishwasher timer" and rest.startswith("It should ask me")
    long_title, long_text = split_title("make buddy tell me the football scores every saturday morning before I get up so that I know")
    assert len(long_title) <= 90 and long_text


@pytest.mark.parametrize("text,idea", [("add a dishwasher timer to what's next", "a dishwasher timer"),
                                       ("put football scores on the website", "football scores"),
                                       ("add to what's next: a bedtime countdown", "a bedtime countdown"),
                                       ("please add reading the weather in french to the roadmap", "reading the weather in french")])
def test_voice_phrases_add_a_next_item(text, idea):
    i = intents.match(text, NOW)
    assert i is not None and i.name == "progress" and i.args["what"] == "add" and i.args["idea"] == idea


@pytest.mark.parametrize("text", ["add milk to my list", "add an alarm to the plan", "put the kettle on", "add a timer for ten minutes"])
def test_ordinary_lists_and_alarms_are_not_the_website(text):
    i = intents.match(text, NOW)
    assert i is None or i.name != "progress"


def test_saying_it_adds_it_without_claude_and_it_is_on_the_page(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    r = run(brain.handle("add a dishwasher timer to what's next", Conversation()))
    assert r.text.startswith("Added, number 1 on what's next: A dishwasher timer") and not claude.requests
    assert brain.progress.public()["next"][0]["title"] == "A dishwasher timer"
    assert "dishwasher timer" in run(brain.handle("what's next on the plan", Conversation())).text


def test_the_page_and_its_data_are_served(settings, apis, claude):
    from buddy.main import create_app
    with TestClient(create_app(settings)) as c:
        page = c.get("/progress")
        assert page.status_code == 200 and "/api/progress" in page.text and 'id="next-list"' in page.text
        d = c.get("/api/progress").json()
        assert d["version"] and "shipped" in d and "next" in d and "todo" in d


def test_the_page_lists_what_buddy_can_do_in_midnight_blue_and_pink_with_solid_shapes(tmp_path):
    d = ProgressBoard(tmp_path).public()
    assert any("projects" in c["title"].lower() for c in d["can"]) and any("inbox" in c["title"].lower() for c in d["can"])
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "web" / "progress.html").read_text()
    assert "#d01a30" in html and "#120104" in html                      # red on dark maroon
    assert 'id="can-list"' in html and "s-lime" in html and "s-ring" in html   # the solid shapes are back
    assert "goo-field" not in html and "blob" not in html                # and no floating blobs


def test_the_shapes_have_depth_not_flat_fills():
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "web" / "progress.html").read_text()
    for cls in (".s-lime{", ".s-ink{", ".s-ring{", ".s-bar{", ".s-lime2{"):
        rule = html[html.index(cls):].split("}", 1)[0]
        assert "box-shadow" in rule, cls
    assert html.count("radial-gradient(circle at 30%") >= 2


def test_only_buddy_2_items_are_shown():
    """Dec 2026: "clear up everything we've done before, so it's just number twos and up"."""
    import re
    from pathlib import Path
    html = (Path(__file__).resolve().parents[1] / "web" / "progress.html").read_text()
    assert not re.search(r'class="no">[01]\.', html) and "patience slider" not in html
