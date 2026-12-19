"""Plan B (Buddy 2): the price before anything is spent. Plain code, a fixed price table, no model at all."""
import json

from buddy import estimate as est
from buddy import spend
from buddy.claude import cache_last


def project(tmp_path):
    (tmp_path / "buddy").mkdir()
    (tmp_path / "buddy" / "weather.py").write_text("def weather_answer():\n    return 'cold'  # weather words\n" * 40)
    (tmp_path / "buddy" / "timers.py").write_text("def timer():\n    pass\n" * 30)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_weather.py").write_text("def test_weather():\n    assert True\n")
    (tmp_path / ".env").write_text("SECRET=1 weather")
    return tmp_path


def test_triage_sorts_requests_without_any_model():
    assert est.triage("fix the LED ring on the board") == "firmware"
    assert est.triage("make your voice slower") == "setting"
    assert est.triage("change the wording of the weather answer") == "small"
    assert est.triage("add a new skill that tells me the tube status") == "feature"
    assert est.triage("make the timer tell me how long is left") == "medium"


def test_the_likely_files_are_found_by_name_and_words_and_secrets_are_skipped(tmp_path):
    root = project(tmp_path)
    files = [f for f, _ in est.likely_files(root, "change the weather answer so it says chilly")]
    assert files[0] == "buddy/weather.py" and ".env" not in files


def test_the_same_request_always_gets_the_same_price(tmp_path):
    root = project(tmp_path)
    a = est.estimate("change the wording of the weather answer", root)
    b = est.estimate("change the wording of the weather answer", root)
    assert a == b and a.kind == "small" and a.model == "haiku"
    assert a.usd > 0 and abs(a.usd_max - a.usd * est.MARGIN) < 1e-12
    assert 0.001 < a.usd < 0.2            # a small Haiku job: pennies, not pounds
    assert a.plan_usd < 0.02              # the plan first: under 2 cents
    feature = est.estimate("add a new skill that tells me the tube status", root)
    assert feature.model == "sonnet" and feature.usd > a.usd * 5


def test_the_price_follows_the_price_table(tmp_path, monkeypatch):
    root = project(tmp_path)
    before = est.estimate("change the wording of the weather answer", root).usd
    monkeypatch.setattr(spend, "PRICES", [("claude-haiku", (2.0, 10.0))] + spend.PRICES)
    after = est.estimate("change the wording of the weather answer", root).usd
    assert abs(after - before * 2) < 1e-9


def test_the_cache_makes_long_jobs_cheaper_than_paying_for_everything_each_step():
    billed, out, raw_in, raw_out = est.tokens_for("medium", [20_000, 8_000])
    assert billed < raw_in * 0.5 and out == raw_out


def test_the_price_is_said_in_pence_with_the_most_it_can_cost(tmp_path):
    e = est.Estimate(kind="small", model="haiku", usd=0.05, usd_max=0.075)
    assert e.say() == "about 4 pence, 6 pence at most, on Haiku"


def test_firmware_and_settings_are_never_priced_as_code(tmp_path):
    assert est.estimate("flash the board with new lights", tmp_path).usd == 0
    assert est.estimate("make your voice slower", tmp_path).usd == 0


def test_guesses_learn_from_how_the_last_jobs_went(tmp_path):
    root = project(tmp_path)
    base = est.estimate("change the wording of the weather answer", root, data_dir=tmp_path)
    for _ in range(5):
        est.remember(tmp_path, base.as_dict(), base.usd * 2)       # it's been costing twice the guess
    again = est.estimate("change the wording of the weather answer", root, data_dir=tmp_path)
    assert abs(again.usd - base.usd * 2) < 1e-9 and again.calibration == 2.0
    rows = [json.loads(x) for x in (tmp_path / "code" / "estimates.jsonl").read_text().splitlines()]
    assert rows[0]["kind"] == "small" and "task" not in rows[0]   # the words asked for aren't kept, only how many


def test_long_coding_jobs_reuse_the_cache_for_their_history():
    msgs = [{"role": "user", "content": "task"}, {"role": "assistant", "content": "ok"},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": "x"}]}]
    out = cache_last(msgs)
    assert out[-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in msgs[-1]["content"][-1]      # the original is left alone
    assert cache_last([{"role": "user", "content": "hi"}])[0]["content"][0]["cache_control"]
