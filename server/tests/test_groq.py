"""Groq is a free helper for small, non-personal text jobs, with a daily cap and a quiet fall-back to Claude."""
import asyncio
import json
from datetime import date, timedelta

import httpx
import pytest

from buddy import spend
from buddy.claude import ClaudeLLM
from buddy.groq import GroqLLM, small_text
from buddy.llm import LLMError
from tests.fakes import claude_message, claude_text


def run(coro):
    return asyncio.run(coro)


class Groq429:
    """A fake Groq: answers per script, remembers what it was sent."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((str(request.url), request.headers.get("authorization"),
                              json.loads(request.content) if request.content else None))
        step = self.steps.pop(0) if self.steps else (200, "Sunny spells and a light breeze.")
        status, text = step
        if "/models" in str(request.url):
            return httpx.Response(status, json={"data": [{"id": "openai/gpt-oss-120b"}, {"id": "openai/gpt-oss-20b"}, {"id": "llama-3.1-8b-instant"}]})
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "no"}}, headers={"retry-after": "30"} if status == 429 else {})
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}],
                                         "usage": {"prompt_tokens": 40, "completion_tokens": 9}})

    def groq(self, settings, key="gsk_test"):
        if key:
            settings.set_secret("GROQ_API_KEY", key)
        return GroqLLM(settings, httpx.AsyncClient(transport=httpx.MockTransport(self.handler)))


def test_a_small_job_is_answered_counted_and_free(settings):
    fake = Groq429((200, "Bright and breezy today."))
    g = fake.groq(settings)
    assert run(g.small("Word this weather line.", "Dry, 10 degrees.")) == "Bright and breezy today."
    assert g.calls_today() == 1 and fake.requests[0][1] == "Bearer gsk_test"
    assert fake.requests[0][2]["model"] == settings["groq_model"]
    s = spend.get(settings).summary()
    assert s["by_kind_usd"].get("groq", 0) == 0 and s["calls"] >= 1  # counted as a call, costs nothing


def test_without_a_key_it_is_never_used(settings):
    g = Groq429().groq(settings, key="")
    assert not g.ready()
    with pytest.raises(LLMError):
        run(g.small("x", "y"))


def test_the_switch_turns_it_off(settings):
    g = Groq429().groq(settings)
    settings.update({"groq_enabled": False})
    assert not g.ready()


def test_the_daily_cap_stops_it(settings):
    settings.update({"groq_daily_calls": 2})
    fake = Groq429()
    g = fake.groq(settings)
    run(g.small("x", "a")); run(g.small("x", "b"))
    assert not g.ready() and g.status()["calls_today"] == 2
    with pytest.raises(LLMError):
        run(g.small("x", "c"))
    assert len(fake.requests) == 2  # the third never left the Mac


def test_a_new_day_starts_the_count_again(settings):
    (settings.data_dir / "groq-usage.json").write_text(
        json.dumps({"day": (date.today() - timedelta(days=1)).isoformat(), "calls": 299}))
    assert Groq429().groq(settings).calls_today() == 0


@pytest.mark.parametrize("status, what", [(401, "key"), (429, "limit"), (500, "HTTP 500")])
def test_when_groq_says_no_it_pauses_instead_of_hammering(settings, status, what):
    fake = Groq429((status, ""))
    g = fake.groq(settings)
    with pytest.raises(LLMError) as e:
        run(g.small("x", "y"))
    assert what in str(e.value) and not g.ready()
    assert len(fake.requests) == 1


def test_small_text_falls_back_to_claude_when_groq_cannot(settings, claude):
    fake = Groq429((429, ""))
    g = fake.groq(settings)
    llm = ClaudeLLM(settings, claude.client())
    settings.set_secret("ANTHROPIC_API_KEY", "sk-ant-test")
    claude.script = [claude_message(claude_text("Mild and dry."))]
    assert run(small_text(g, llm, "Word it.", "Mild, dry.")) == ("Mild and dry.", "claude")
    # and with Groq paused, the next job goes straight to Claude without asking Groq again
    claude.script = [claude_message(claude_text("Chilly."))]
    assert run(small_text(g, llm, "Word it.", "Chilly.")) == ("Chilly.", "claude") and len(fake.requests) == 1


def test_small_text_uses_groq_when_it_can_and_claude_is_untouched(settings, claude):
    g = Groq429((200, "Lovely day.")).groq(settings)
    llm = ClaudeLLM(settings, claude.client())
    assert run(small_text(g, llm, "Word it.", "Fine.")) == ("Lovely day.", "groq") and not claude.requests


@pytest.mark.parametrize("status, code", [(200, 200), (401, 401)])
def test_saving_a_key_is_checked(settings, status, code):
    g = Groq429((status, "")).groq(settings)
    assert run(g.check())[0] == code


def test_a_model_groq_does_not_have_is_called_out(settings):
    settings.update({"groq_model": "retired-model"})
    code, message = run(Groq429().groq(settings).check())
    assert code == 404 and "retired-model" in message and "llama-3.1-8b-instant" in message


def test_a_thinking_model_is_asked_to_think_little_and_its_thoughts_are_dropped(settings):
    seen = {}

    class Fake(Groq429):
        def handler(self, request):
            import json as _j
            if "/chat/completions" in str(request.url):
                seen.update(_j.loads(request.content))
                return httpx.Response(200, json={"choices": [{"message": {"content": "<think>hmm</think>Morning."}}], "usage": {}})
            return super().handler(request)
    g = Fake().groq(settings)
    assert run(g.small("sys", "hi")) == "Morning."
    assert seen["reasoning_effort"] == "low" and seen["include_reasoning"] is False and seen["max_tokens"] >= 400
