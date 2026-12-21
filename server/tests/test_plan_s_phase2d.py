"""Plan S, phase 2d: one "for Buddy?" decision, with every clue in it, logged and tuned from Wells's labels.

Made-up wording close to the evenings of 13-20 Dec 2026.
"""
import json

import pytest

from buddy import forbuddy, wakeguard
from buddy.forbuddy import Clues, decide_wake, decide_words, tuned_sure_at

CALM = wakeguard.Mood()


def test_the_clues_are_kept_in_one_record_for_the_log():
    c = Clues(score=0.912, quiet=False, music=True, music_db=-31.04, voice=False, asked=False, buddy_spoke_s=42.0)
    d = c.as_dict()
    assert d["score"] == 0.91 and d["music"] is True and d["voice"] is False and "asked" not in d
    assert Clues().as_dict() == {}


def test_a_clear_wake_over_music_is_a_wake_and_says_so():
    d = decide_wake(Clues(score=0.9, quiet=False, music=True), CALM)
    assert d.verdict == "wake" and "over music" in d.reason and d.clues["music"] is True


def test_an_unsure_wake_in_a_noisy_room_still_needs_the_words_to_start_with_hey_buddy():
    d = decide_wake(Clues(score=0.6, quiet=False), CALM)
    assert d.verdict == "listen_unsure"


def test_an_unsure_hit_right_after_buddy_asked_something_is_an_answer_not_a_tv():
    d = decide_wake(Clues(score=0.6, quiet=False, asked=True, buddy_spoke_s=4.0), CALM)
    assert d.verdict == "wake" and "had just asked" in d.reason
    d = decide_wake(Clues(score=0.6, quiet=False, asked=True, buddy_spoke_s=90.0), CALM)
    assert d.verdict == "listen_unsure"  # a minute and a half later: the question is old


def test_it_never_wakes_for_a_faint_hit_in_a_strict_evening_whatever_else_is_true():
    strict = wakeguard.Mood(strict=True, why="people are chatting")
    assert decide_wake(Clues(score=0.55, quiet=False, asked=False), strict).verdict == "ignore"


def test_a_known_voice_with_a_request_needs_no_claude_judge():
    c = Clues(voice=True, quiet=False)
    d = decide_words("wake", "can you turn the lights off in the hall", c, CALM)
    assert d.verdict == "answer" and "your voice" in d.reason and d.clues["is_request"] is True


def test_a_plain_answer_to_buddys_question_needs_no_judge():
    d = decide_words("wake", "yes please", Clues(asked=True, buddy_spoke_s=3.0), CALM)
    assert d.verdict == "answer"


def test_something_unclear_from_nobody_in_particular_still_goes_to_the_judge():
    d = decide_words("wake", "that's what she said about the film", Clues(voice=None), CALM)
    assert d.verdict == "judge"


def test_the_words_rules_still_win_when_they_say_ignore():
    d = decide_words("unsure", "and then the train goes underground", Clues(voice=True), CALM)
    assert d.verdict == "ignore" and "didn't start" in d.reason


def labelled(rows):
    return [{"score": s, "label": "for_buddy" if y else "not_for_buddy", "kind": "wake"} for s, y in rows]


def test_too_few_labels_leave_the_threshold_alone():
    assert tuned_sure_at(labelled([(0.9, True)] * 10), 0.8) == 0.8
    assert tuned_sure_at([], 0.8) == 0.8
    assert tuned_sure_at(labelled([(0.9, True)] * 30), 0.8) == 0.8  # only one kind of label


def test_the_threshold_moves_to_where_the_labels_say_but_not_far():
    # real calls start at 0.74; things that weren't for Buddy go up to 0.70
    rows = [(0.74 + i * 0.01, True) for i in range(14)] + [(0.55 + i * 0.01, False) for i in range(16)]
    assert tuned_sure_at(labelled(rows), 0.80) == pytest.approx(0.72, abs=0.021)
    # everything real was weak and nothing wrong was strong: it can only move 8 points
    rows = [(0.5, True)] * 13 + [(0.3, False)] * 13
    assert tuned_sure_at(labelled(rows), 0.80) == 0.8  # real calls out of reach: no move helps, so it stays
    rows = [(0.75, True)] * 13 + [(0.3, False)] * 13
    assert tuned_sure_at(labelled(rows), 0.80) == pytest.approx(0.75)  # the nearest to 0.80 that hears every real call


def test_follow_ups_are_not_counted_in_the_tuning():
    rows = labelled([(0.9, True)] * 30 + [(0.4, False)] * 30)
    for r in rows:
        r["kind"] = "follow-up"
    assert tuned_sure_at(rows, 0.8) == 0.8


def test_the_clues_read_in_plain_words():
    t = forbuddy.clues_text(Clues(score=0.7, music=True, music_db=-30.0, voice=True, is_request=True,
                                  confidence=0.55).as_dict())
    assert "wake score 0.7" in t and "music on (-30.0 dB)" in t and "your voice" in t and "55% sure" in t


def test_the_decision_is_in_the_wake_log_with_its_clues(tmp_path):
    log = wakeguard.WakeLog(tmp_path)
    d = decide_wake(Clues(score=0.9, quiet=False, music=True), CALM)
    wid = log.add(score=0.9, decision=d.verdict, reason=d.reason, clues=d.clues)
    assert log.get(wid)["clues"]["music"] is True
    assert json.loads((tmp_path / "wake_log.jsonl").read_text().splitlines()[0])["clues"]["score"] == 0.9


def test_the_wakes_page_shows_the_clues_and_the_threshold(settings):
    from fastapi.testclient import TestClient
    from buddy.main import create_app
    app = create_app(settings)
    with TestClient(app) as c:
        hub = app.state.hub
        hub.wakes.add(kind="wake", decision="wake", reason="clear", score=0.9,
                      clues=Clues(score=0.9, music=True, voice=True).as_dict())
        d = c.get("/api/wakes?all=1").json()
        assert "wake score 0.9" in d["items"][0]["clues_text"] and "music on" in d["items"][0]["clues_text"]
        assert d["threshold"]["using"] == d["threshold"]["set"]
        page = c.get("/wakes").text
        assert "clues_text" in page and "threshold.using" in page
