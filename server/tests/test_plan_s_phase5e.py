"""Plan S phase 5: the weekly scorecard, from made-up chats and timings."""
import json
import time

from fastapi.testclient import TestClient

from buddy import scorecard
from buddy.main import create_app

NOW = 2_000_000_000.0
DAY = 86400


def write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_this_week_against_last(tmp_path):
    write(tmp_path / "chats.jsonl", [
        {"t": NOW - 1 * DAY, "role": "user", "content": "say that again"},
        {"t": NOW - 1 * DAY, "role": "assistant", "content": "It's five."},
        {"t": NOW - 2 * DAY, "role": "user", "content": "No, I said Epic"},
        {"t": NOW - 2 * DAY, "role": "user", "content": "what time is it"},
        {"t": NOW - 3 * DAY, "role": "user", "content": "play something"},
        {"t": NOW - 10 * DAY, "role": "user", "content": "was that for me"},
        {"t": NOW - 10 * DAY, "role": "user", "content": "hello"},
    ])
    write(tmp_path / "timings.jsonl", [{"t": NOW - DAY, "total": ms} for ms in (900, 1200, 1800, 2600)]
          + [{"t": NOW - DAY, "total": None}] + [{"t": NOW - 9 * DAY, "total": 3000}])
    write(tmp_path / "turns.jsonl", [{"t": NOW - DAY, "thumbs": "down"}, {"t": NOW - DAY, "thumbs": None}])
    c = scorecard.card(tmp_path, NOW)
    t, last = c["this_week"], c["last_week"]
    assert t["lines"] == 4 and t["again"] == 1 and t["corrections"] == 1 and t["one_correction_in"] == 4
    assert t["speed_turns"] == 4 and t["median_ms"] == 1500 and t["under_1500"] == 0.5 and t["under_2500"] == 0.75
    assert t["thumbs_down"] == 1 and t["turns_kept"] == 2
    assert last["lines"] == 2 and last["again"] == 1 and last["median_ms"] == 3000 and last["corrections"] == 0


def test_an_empty_week_is_fine(tmp_path):
    c = scorecard.card(tmp_path, NOW)
    assert c["this_week"]["lines"] == 0 and c["this_week"]["median_ms"] is None and c["this_week"]["one_correction_in"] is None


def test_the_api(settings):
    r = TestClient(create_app(settings=settings)).get("/api/scorecard").json()
    assert r["targets"]["under_2500"] == 0.9 and "this_week" in r
