"""Plan S phase 5: the 3am self-check. Quiet when all is well, one clear sentence about each problem when not."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from buddy import selfcheck
from buddy.health import Finding


def run(c):
    return asyncio.run(c)


def test_a_mic_that_sends_only_zeros_is_a_wiring_problem():
    now = 10_000.0
    dead = SimpleNamespace(name="buddy-desk", mic_seen_at=now - 1, mic_live_at=now - 20 * 60)
    fine = SimpleNamespace(name="buddy-desk", mic_seen_at=now - 1, mic_live_at=now - 5)
    off = SimpleNamespace(name="buddy-desk", mic_seen_at=now - 3600, mic_live_at=now - 3700)  # not sending at all: not THIS problem
    new = SimpleNamespace(name="x", mic_seen_at=0.0, mic_live_at=0.0)
    got = selfcheck.mic_finding([dead, fine, off, new], now)
    assert len(got) == 1 and "20 minutes" in got[0].detail and "loose wire" in got[0].detail


def test_the_boards_own_warnings_and_spotify_are_picked_up():
    got = selfcheck.board_findings({"devices": [{"warnings": ["memory low: 20 KB free"]}, {"warnings": []}]})
    assert len(got) == 1 and "memory low" in got[0].detail
    assert selfcheck.board_findings({"devices": []}) == []
    assert selfcheck.spotify_finding(True, False) and not selfcheck.spotify_finding(True, True) and not selfcheck.spotify_finding(False, False)


def test_reading_the_replays_answer():
    assert selfcheck.parse_replay("1207 real lines, 0 handled differently, 0 crashed.", 0)[0].ok
    f = selfcheck.parse_replay("1207 real lines, 3 handled differently, 0 crashed.\n...", 1)[0]
    assert not f.ok and "3 of your 1207" in f.detail
    f = selfcheck.parse_replay("1207 real lines, 0 handled differently, 2 crashed.", 1)[0]
    assert not f.ok and "crash" in f.detail
    assert not selfcheck.parse_replay("Traceback...", 1)[0].ok and selfcheck.parse_replay("Nothing to replay yet.", 0)[0].ok


def test_only_problems_are_said_and_only_once(tmp_path):
    store = selfcheck.Store(tmp_path / "selfcheck.json")
    store.save(selfcheck.build([Finding("Claude", True), Finding("the voice", True)]))
    assert store.pending() == ""  # all good: silence
    store.save(selfcheck.build([Finding("Claude", True), Finding("Spotify", False, "Spotify has disconnected"),
                                Finding("the mic", False, "the mic has been silent")]))
    said = store.pending()
    assert "a few things" in said and "Spotify has disconnected." in said and "The mic has been silent." in said and "Claude" not in said
    store.mark_told()
    assert store.pending() == ""
    assert selfcheck.Store(tmp_path / "selfcheck.json").report.told  # and it stays told after a restart


def test_one_problem_reads_naturally_and_old_news_is_dropped(tmp_path):
    store = selfcheck.Store(tmp_path / "s.json")
    store.save(selfcheck.build([Finding("x", False, "the disk is nearly full")]))
    assert "there's one thing: The disk is nearly full." in store.pending()
    store.save(selfcheck.build([Finding("x", False, "old")], now=time.time() - 40 * 3600))
    assert store.pending() == ""  # not said a day and a half later


def test_the_replay_runs_apart_from_buddy_and_reports(tmp_path, monkeypatch):
    got = {}

    async def fake(*cmd, **kw):
        got["cmd"], got["env"] = cmd, kw["env"]

        class P:
            returncode = 1

            async def communicate(self):
                return b"5 real lines, 1 handled differently, 0 crashed.\n", None
        return P()
    monkeypatch.setattr(selfcheck.asyncio, "create_subprocess_exec", fake)
    f = run(selfcheck.replay(tmp_path))
    assert not f[0].ok and "nice" in got["cmd"][0] and "buddy.replay" in got["cmd"] and got["env"]["BUDDY_DATA_DIR"] == str(tmp_path)
    assert "ANTHROPIC_API_KEY" not in got["env"]  # nothing secret goes along


def test_through_the_hub_the_check_runs_and_the_morning_says_it(settings, monkeypatch):
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")

    async def no_replay(data_dir, timeout_s=900):
        return [Finding("my own handling of your lines", True)]
    monkeypatch.setattr(selfcheck, "replay", no_replay)
    s.role, s.mic_seen_at, s.mic_live_at = "device", time.time(), time.time() - 3600
    run(hub.run_selfcheck())
    assert any("silence" in p for p in hub.selfcheck.report.problems)
    said = []

    async def announce(sess, text, **how):
        said.append(text)
        return True
    hub.announce = announce
    hub.awake = True
    run(hub.deliver_selfcheck())
    assert said and "silence" in said[0] and hub.selfcheck.pending() == ""
    run(hub.deliver_selfcheck())
    assert len(said) == 1  # once
