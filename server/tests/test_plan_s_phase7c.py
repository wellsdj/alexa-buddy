"""Plan S phase 7c: speed. A plain command is answered after a shorter pause; the fixed part of the prompt is kept an hour."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from buddy import hub as hubmod
from buddy.hub import INSTANT_AFTER_MS, FINISHED_AFTER_MS, Session


def fake(settings, text, quiet_ms, same_speech=True):
    done = asyncio.new_event_loop().create_future()
    done.set_result(text)

    class Task:
        def done(self): return True
        def cancelled(self): return False
        def exception(self): return None
        def result(self): return text
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    s.endpointer = SimpleNamespace(silent_run=quiet_ms / 20, chunk_s=0.02, speech_chunks=10)
    s.early = {"task": Task(), "speech_chunks": 10 if same_speech else 9}
    s.silent, s.follow_up = None, ""
    return s


def test_a_plain_command_goes_after_the_short_pause_and_a_question_waits_longer(settings):
    q = (INSTANT_AFTER_MS + FINISHED_AFTER_MS) // 2
    assert fake(settings, "What time is it?", q)._said_it_all()
    assert fake(settings, "Louder.", q)._said_it_all()
    assert not fake(settings, "Why is the sky blue?", q)._said_it_all()          # Claude's: the normal pause
    assert fake(settings, "Why is the sky blue?", FINISHED_AFTER_MS + 20)._said_it_all()
    assert not fake(settings, "What time is it?", INSTANT_AFTER_MS - 100)._said_it_all()  # never faster than this


def test_a_half_said_command_is_never_cut_short(settings):
    q = (INSTANT_AFTER_MS + FINISHED_AFTER_MS) // 2
    for half in ("set a timer for", "what time is", "turn the volume to", "play"):
        assert not fake(settings, half, q)._said_it_all(), half
    assert not fake(settings, "Louder.", q, same_speech=False)._said_it_all()  # they carried on talking


def test_the_fixed_part_of_the_prompt_is_kept_for_an_hour():
    from buddy.claude import FIXED_CACHE, convert_messages, convert_tools
    assert FIXED_CACHE == {"type": "ephemeral", "ttl": "1h"}
    system, _ = convert_messages([{"role": "system", "content": "rules", "cache": True},
                                  {"role": "system", "content": "now"}, {"role": "user", "content": "hi"}])
    assert system[0]["cache_control"]["ttl"] == "1h" and "cache_control" not in system[1]
    tools = convert_tools([{"function": {"name": "a"}, "cache": True}])
    assert tools[0]["cache_control"]["ttl"] == "1h"


def test_slow_days_are_reported_with_where_the_time_went(tmp_path):
    import json
    import time
    from buddy import scorecard
    now = time.time()
    rows = [{"t": now - 3600, "total": 4200, "ears": 300, "haiku": 3000, "voice": 400} for _ in range(10)]
    (tmp_path / "timings.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    said = scorecard.slow_problem(tmp_path, now)
    assert "slow" in said and "Claude" in said and "4.2 seconds" in said
    rows = [{"t": now - 3600, "total": 1200, "haiku": 500} for _ in range(10)]
    (tmp_path / "timings.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert scorecard.slow_problem(tmp_path, now) == ""
    assert scorecard.slow_problem(tmp_path / "nothing", now) == ""
