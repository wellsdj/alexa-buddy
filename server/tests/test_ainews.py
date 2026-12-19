"""The daily AI news: free public lists, no tokens, only what's new, said once, and silent when there's nothing."""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from buddy.ainews import AiNews
from buddy.brain import Conversation
from tests.test_claude import make_brain
from tests.test_quiet_wake import setup

NOW = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)


def run(coro):
    return asyncio.run(coro)


def day(n):  # n days before NOW, as Hugging Face writes dates
    return (NOW - timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Feeds:
    """Fake Hugging Face, Anthropic and Groq lists."""

    def __init__(self):
        self.hf = {}          # author -> [(id, days_old)]
        self.claude = []      # [(id, display_name)]
        self.groq = []
        self.down = set()
        self.calls = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        if "huggingface.co" in url:
            author = request.url.params["author"]
            if "hf" in self.down:
                return httpx.Response(500)
            return httpx.Response(200, json=[{"id": i, "createdAt": day(d)} for i, d in self.hf.get(author, [])])
        if "api.anthropic.com" in url:
            return httpx.Response(200, json={"data": [{"id": i, "display_name": n} for i, n in self.claude]})
        if "api.groq.com" in url:
            return httpx.Response(200, json={"data": [{"id": i} for i in self.groq]})
        return httpx.Response(404)

    def news(self, settings):
        return AiNews(settings, httpx.AsyncClient(transport=httpx.MockTransport(self.handler)))


def local_today():
    return NOW.astimezone().date().isoformat()


def test_the_first_look_only_learns_so_it_is_silent(settings):
    f = Feeds(); f.hf = {"deepseek-ai": [("deepseek-ai/V4", 2), ("deepseek-ai/V3", 40)]}
    n = f.news(settings)
    assert run(n.refresh(NOW)) == []
    assert n.pending(local_today()) == ""
    assert "only just started" in run(n.spoken(NOW))


def test_a_new_recent_model_is_announced_once(settings):
    f = Feeds(); n = f.news(settings)
    f.hf = {"deepseek-ai": [("deepseek-ai/V4", 2)]}
    run(n.refresh(NOW))
    f.hf = {"deepseek-ai": [("deepseek-ai/V4.1-Flash", 1), ("deepseek-ai/V4", 2)]}
    assert run(n.refresh(NOW)) == ["DeepSeek released V4.1-Flash."]
    assert n.pending(local_today()) == "Quick AI news. DeepSeek released V4.1-Flash."
    n.mark_said(local_today())
    assert n.pending(local_today()) == ""
    assert run(n.refresh(NOW)) == []  # nothing new the next time: silent


def test_old_models_and_repackaged_files_are_not_news(settings):
    f = Feeds(); n = f.news(settings)
    f.hf = {"Qwen": [("Qwen/Qwen3-8B", 3)]}
    run(n.refresh(NOW))
    f.hf = {"Qwen": [("Qwen/Qwen3-8B-GGUF", 1), ("Qwen/Qwen3-8B-AWQ", 1), ("Qwen/Old-One", 60), ("Qwen/Qwen3-8B", 3)]}
    assert run(n.refresh(NOW)) == []


def test_several_from_one_maker_is_one_sentence(settings):
    f = Feeds(); n = f.news(settings)
    run(n.refresh(NOW))
    f.hf = {"Qwen": [("Qwen/A", 1), ("Qwen/B", 1), ("Qwen/C", 2)]}
    assert run(n.refresh(NOW)) == ["Qwen released 3 new models, including A."]


def test_at_most_three_sentences_a_day(settings):
    f = Feeds(); n = f.news(settings)
    run(n.refresh(NOW))
    f.hf = {a: [(f"{a}/New-{a[:3]}", 1)] for a in ("deepseek-ai", "Qwen", "google", "mistralai", "openai")}
    assert len(run(n.refresh(NOW))) == 3


def test_a_dead_feed_is_skipped_not_an_error(settings):
    f = Feeds(); f.down = {"hf"}; n = f.news(settings)
    assert run(n.refresh(NOW)) == []  # no crash, nothing said


def test_a_new_claude_model_is_noticed_with_the_key_and_ignored_without(settings):
    f = Feeds(); f.claude = [("claude-haiku-5-5", "Claude Haiku 5.5")]
    settings.set_secret("ANTHROPIC_API_KEY", "")
    n = f.news(settings)
    run(n.refresh(NOW))
    assert not any("anthropic.com" in c for c in f.calls)  # no key: never asked
    settings.set_secret("ANTHROPIC_API_KEY", "sk-ant-test")
    run(n.refresh(NOW))                                    # learns what exists
    f.claude.append(("claude-opus-5-6", "Claude Opus 5.6"))
    assert "Anthropic has a new model: Claude Opus 5.6." in run(n.refresh(NOW))


def test_a_new_groq_model_is_noticed(settings):
    f = Feeds(); f.groq = ["llama-3.1-8b-instant"]
    settings.set_secret("GROQ_API_KEY", "gsk_test")
    n = f.news(settings)
    run(n.refresh(NOW))
    f.groq.append("qwen3-32b")
    assert "Groq now has qwen3-32b." in run(n.refresh(NOW))


@pytest.mark.parametrize("text", ["any new AI models?", "what's new in AI", "is there any AI news", "anything new in AI",
                                  "have any new frontier models come out"])
def test_the_question_is_a_quick_command(text):
    from buddy import intents
    i = intents.match(text, NOW)
    assert i is not None and i.name == "ai_news"


def test_asking_answers_without_claude(settings, apis, claude):
    brain = make_brain(settings, apis, claude)

    class Fake:
        async def spoken(self, now=None):
            return "Here's what's new. Qwen released A."
    brain.ainews = Fake()
    reply = run(brain.handle("hey buddy, any new AI models?", Conversation()))
    assert reply.text == "Here's what's new. Qwen released A." and not claude.requests


def test_the_news_is_said_once_a_day_and_only_when_awake(settings):
    hub, s, ws, spoken = setup(settings, "")
    n = hub.ainews
    n.state.update({"day": hub.brain.now().date().isoformat(), "headlines": ["Qwen released A."], "said_day": ""})
    said = []

    async def fake_announce(sess, text, note="", **how):
        said.append(text)
        return True
    hub.announce = fake_announce
    hub.awake = False
    assert run(hub.deliver_ai_news(s)) is False and not said          # asleep: nothing
    hub.awake = True
    assert run(hub.deliver_ai_news(s)) is True and said == ["Quick AI news. Qwen released A."]
    assert run(hub.deliver_ai_news(s)) is False and len(said) == 1    # already said today
