"""The flow, part 3 (22 Dec 2026): it gets the job done, says one number, and knows what happened."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from buddy import closers, honesty
from buddy.alarms import AlarmStore
from buddy.brain import Conversation
from buddy.skills.alarms import repeat_of
from buddy.skills.convert import say_money, work_out
from tests.fakes import claude_message, claude_text, claude_tool, told
from tests.test_claude import make_brain

run = asyncio.run


# ---------- promises ----------
@pytest.mark.parametrize("said", ["I'm checking that now.", "Right, I'll look that up.", "Let me check.", "On it.", "Sure. Give me a second."])
def test_a_promise_with_nothing_running_is_caught(said):
    assert honesty.promise(said, [])
    assert not honesty.promise(said, ["web_search({}) -> found"])


@pytest.mark.parametrize("said", ["I'll check again tomorrow.", "I'll look when it's done.", "Shall I check?", "It's 12 degrees.",
                                  "You should check the oven.", "I'll remind you at seven."])
def test_these_are_not_empty_promises(said):
    assert not honesty.promise(said, [])


def test_im_checking_is_sent_back_to_be_done(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("I'm checking that now.")),
                     claude_message(claude_tool("list_alarms", {})), claude_message(claude_text("Nothing's set for Friday."))]
    r = run(brain.handle("is there anything I ought to know about before Friday", Conversation()))
    assert r.text == "Nothing's set for Friday." and len(claude.requests) == 3


# ---------- offers ----------
@pytest.mark.parametrize("text,left", [
    ("It's 330 metres tall. Want me to compare it with the Shard?", "It's 330 metres tall."),
    ("Paris. Let me know if you want more.", "Paris."),
    ("Shall I delete all of them?", "Shall I delete all of them?"),
    ("You've got three alarms. Shall I cancel them?", "You've got three alarms. Shall I cancel them?"),
    ("What time should I set it for?", "What time should I set it for?"),
    ("Want a longer one?", "Want a longer one?")])
def test_offers_come_off_the_end(text, left):
    assert closers.drop_offers(text) == left


# ---------- sums and money ----------
def test_sums():
    assert work_out("17.5/100*240") == 42 and work_out("2^10") == 1024 and work_out("sqrt(81)") == 9
    for bad in ("__import__('os')", "9**9**9", "open('x')", "1/0", "a+1"):
        with pytest.raises(ValueError):
            work_out(bad)
    assert say_money(39.1065, "GBP") == "£39.11" and say_money(1234.5, "USD") == "1,234 US dollars"


def test_dollars_to_pounds_is_one_number_in_one_go(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    asked = []

    def rates(request):
        asked.append(str(request.url))
        return httpx.Response(200, json={"base": "USD", "date": "2026-12-21", "rates": {"GBP": 0.78}})
    brain.rates_client = httpx.AsyncClient(transport=httpx.MockTransport(rates))
    claude.script = [claude_message(claude_tool("convert", {"amount": 50, "from": "USD", "to": "GBP"}))]
    r = run(brain.handle("what's 50 dollars in pounds", Conversation()))
    assert r.text == "That's about £39." and len(claude.requests) == 0
    claude.script = [claude_message(claude_tool("convert", {"amount": 100, "from": "USD", "to": "GBP"}))]
    assert run(brain.handle("what's 100 dollars in pounds", Conversation())).text == "That's about £78."
    assert len(asked) == 1  # the rate is kept a few hours


# ---------- alarms ----------
def test_every_alarm_has_a_history(tmp_path):
    st = AlarmStore(tmp_path / "alarms.json")
    a = st.add_alarm("20:00", label="film")
    st.edit(a.id, hhmm="21:00")
    st.fired(a.id)
    b = st.add_timer(60)
    st.cancel(b.id)
    assert [r["what"] for r in st.history()] == ["set", "changed", "went off", "set", "cancelled"]
    assert "film alarm" in st.history_text() and "went off" in st.history_text()
    assert AlarmStore(tmp_path / "alarms.json").history()  # still there after a restart


def test_claude_can_read_the_history(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.alarms.cancel(brain.alarms.add_alarm("20:00", label="film").id)
    out, _, _ = run(brain.tool_list_alarms({"history": True}, Conversation(), {}))
    assert "cancelled" in out and "film" in out


@pytest.mark.parametrize("said,given,want", [
    ("wake me every morning at ten past seven", "", "daily"), ("alarm at 7 every weekday", None, "weekdays"),
    ("remind me each Monday to take the bins out", "", "mon"), ("wake me at 7", "", None),
    ("every day at 7 please", "mon,tue", "mon,tue")])
def test_every_means_every(said, given, want):
    assert repeat_of({"repeat": given}, {"said": said}) == want


# ---------- knowing itself ----------
def test_it_can_say_which_ears_are_installed(tmp_path, monkeypatch):
    from buddy import selfknow, stt
    d = tmp_path / "parakeet-tdt-0.6b-v2"
    d.mkdir()
    (d / "encoder.onnx").write_bytes(b"0" * 2_000_000)
    monkeypatch.setattr(stt, "PARAKEET_DIR", d)
    monkeypatch.setattr(stt, "EARS_DIR", tmp_path / "none")
    assert "parakeet-tdt-0.6b-v2, 2 MB" in selfknow.ears_line()


def test_jobs_are_told_as_they_really_stand(settings, apis, claude):
    from types import SimpleNamespace
    brain = make_brain(settings, apis, claude)
    brain.online = SimpleNamespace(busy=False, jobs=[1], waiting=False, status=lambda: "Job: tennis court. Status: done.")
    run(brain.handle("so how did the tennis thing turn out in the end", Conversation()))
    assert "Status: done" in told(claude.requests[0])
