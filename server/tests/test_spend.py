"""The cost meter: every Claude call is counted, priced, kept on disk and can be asked about."""
import asyncio
import json
from datetime import date, datetime

from fastapi.testclient import TestClient

from buddy import intents, spend
from buddy.claude import ClaudeLLM
from buddy.main import create_app


def run(coro):
    return asyncio.run(coro)


def test_price_of_one_call():
    # 1M fresh Haiku input tokens = 10 cents; 1M output = 50; cached reads cost a tenth; cache writes a quarter more
    u = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert spend.cost_usd("claude-haiku-5-5", u) == 0.6
    assert spend.cost_usd("claude-sonnet-5-5", u) == 12.0
    cached = {"cache_read_input_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000}
    assert round(spend.cost_usd("claude-haiku-5-5", cached), 4) == round(0.01 + 0.125, 4)
    assert spend.cost_usd("some-new-model", {"input_tokens": 1_000_000}) == 3.0  # unknown: not counted as free


def test_meter_adds_up_and_survives_a_restart(tmp_path):
    m = spend.SpendMeter(tmp_path)
    m.record("claude-haiku-5-5", {"input_tokens": 4000, "output_tokens": 20}, "talk")
    m.record("claude-sonnet-5-5", {"input_tokens": 1000, "output_tokens": 500}, "think")
    expect = (4000 * 0.1 + 20 * 0.5) / 1e6 + (1000 * 2 + 500 * 10) / 1e6
    assert abs(m.today() - expect) < 1e-9 and abs(m.month() - expect) < 1e-9
    again = spend.SpendMeter(tmp_path)  # a new run of the server reads the file back
    assert abs(again.today() - expect) < 1e-9
    s = again.summary()
    assert s["calls"] == 2 and set(s["by_kind_usd"]) == {"talk", "think"} and s["estimate"] is True


def test_a_damaged_line_or_odd_usage_never_breaks_anything(tmp_path):
    (tmp_path / "spend.jsonl").write_text("not json\n" + json.dumps({"day": date.today().isoformat(), "usd": 0.5}) + "\n")
    m = spend.SpendMeter(tmp_path)
    assert m.today() == 0.5
    assert m.record("claude-haiku-5-5", None) == 0.0
    assert m.record("claude-haiku-5-5", {"input_tokens": None}) == 0.0


def test_old_lines_are_counted_at_the_right_price(tmp_path):
    (tmp_path / "spend.jsonl").write_text(json.dumps({"day": date.today().isoformat(), "model": "claude-haiku-5-5", "usd": 1.0,
                                                      "usage": {"input_tokens": 1_000_000}}) + "\n")
    assert abs(spend.SpendMeter(tmp_path).today() - 0.1) < 1e-9


def test_cached_share(tmp_path):
    m = spend.SpendMeter(tmp_path)
    m.record("claude-haiku-5-5", {"input_tokens": 100, "cache_read_input_tokens": 900, "output_tokens": 5})
    assert m.summary()["cached_share"] == 0.9


def test_saying_money():
    assert spend.say_money(0) == "less than a penny"
    assert spend.say_money(0.05) == "about 4 pence"
    assert spend.say_money(2.0) == "about 1 pound 58"
    assert spend.say_money(12.66) == "about 10 pounds"


def test_every_claude_call_is_counted(settings, claude):
    llm = ClaudeLLM(settings, claude.client())
    run(llm.chat([{"role": "user", "content": "hi"}]))
    run(llm.chat([{"role": "user", "content": "plan"}], tier="smart"))
    m = spend.get(settings)
    kinds = m.summary()["by_kind_usd"]
    assert m.summary()["calls"] == 2 and "talk" in kinds and "think" in kinds and m.today() > 0


def test_spoken_question_intents():
    now = datetime.now()
    for q in ["what have I spent", "How much have I spent this month?", "how much has Buddy cost",
              "what's my spend", "um how much have I spent so far", "how much is Buddy costing me"]:
        i = intents.match(q, now)
        assert i and i.name == "spend", q
    for q in ["what time is it", "how much is a pint of milk", "I spent the day at school"]:
        i = intents.match(q, now)
        assert not (i and i.name == "spend"), q


def test_status_and_spend_endpoint(settings, claude, apis):
    app = create_app(settings)
    with TestClient(app) as c:
        assert c.get("/api/spend").json()["estimate"] is True
        assert c.get("/api/status").json()["spend"]["calls"] >= 0
