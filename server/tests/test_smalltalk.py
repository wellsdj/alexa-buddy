"""Small talk and weather wording go to Groq; real conversation stays with Claude (and its cache)."""
import asyncio
import time

import pytest

from buddy import smalltalk
from buddy.brain import Conversation
from buddy.llm import LLMError
from tests.fakes import claude_message, claude_text
from tests.test_claude import make_brain


def run(coro):
    return asyncio.run(coro)


class FakeGroq:
    def __init__(self, reply="Morning. You're up, then.", ok=True):
        self.reply, self.ok, self.calls = reply, ok, []

    def ready(self):
        return self.ok

    async def small(self, system, prompt, *, max_tokens=200):
        self.calls.append((system, prompt))
        if not self.ok:
            raise LLMError("down")
        return self.reply


@pytest.mark.parametrize("text", ["good morning", "Hello buddy", "hey", "how are you", "how's it going", "you're funny",
                                  "I'm bored", "I'm back", "lol", "good job", "what's up", "you alright?", "love you buddy"])
def test_pleasantries_count_as_small_talk(text):
    assert smalltalk.is_small_talk(text)


@pytest.mark.parametrize("text", ["what's the capital of france", "good morning, set an alarm for seven", "tell me a joke",
                                  "how do volcanoes work", "can you play some music", "remind me to ring dad",
                                  "I'm bored of my homework, what is due", "who won the football", "good morning what's the weather",
                                  "", "how are you and what is two plus two please explain it all to me now"])
def test_real_requests_are_never_small_talk(text):
    assert not smalltalk.is_small_talk(text)


def test_good_replies_look_like_buddy():
    assert smalltalk.good_reply("Morning. You're up, then.")
    for bad in ["", "**Hello!**", "Hi 😀", "As an AI language model I cannot", "see https://x.com", "word " * 50, "Certainly! Hello"]:
        assert not smalltalk.good_reply(bad)


def test_small_talk_goes_to_groq_and_costs_claude_nothing(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.groq = FakeGroq()
    r = run(brain.handle("good morning", Conversation()))
    assert r.text == "Morning. You're up, then." and r.intent == "smalltalk" and r.model.startswith("groq/")
    assert not claude.requests


def test_groq_is_sent_only_a_voice_description_and_the_line(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.memory.add("Allergic to peanuts", pinned=True)
    brain.groq = FakeGroq()
    run(brain.handle("good morning", Conversation()))
    system, prompt = brain.groq.calls[0]
    assert "peanuts" not in system + prompt and prompt == 'They said: "good morning"'
    assert "British" in system and len(system) < 1500


def test_groq_down_or_off_means_claude_answers(settings, apis, claude):
    claude.script.append(claude_message(claude_text("Morning!")))
    brain = make_brain(settings, apis, claude)
    brain.groq = FakeGroq(ok=False)
    r = run(brain.handle("good morning", Conversation()))
    assert r.text == "Morning!" and r.intent != "smalltalk" and claude.requests
    claude.script.append(claude_message(claude_text("Hello!")))
    brain.groq = None
    assert run(brain.handle("hello", Conversation())).text == "Hello!"


def test_a_reply_that_does_not_sound_like_buddy_is_dropped_for_claude(settings, apis, claude):
    claude.script.append(claude_message(claude_text("Morning.")))
    brain = make_brain(settings, apis, claude)
    brain.groq = FakeGroq(reply="As an AI language model, hello!")
    assert run(brain.handle("good morning", Conversation())).text == "Morning."


def test_after_two_small_talk_replies_a_chat_is_under_way_and_claude_takes_over(settings, apis, claude):
    claude.script.append(claude_message(claude_text("Oh, not bad at all.")))
    brain = make_brain(settings, apis, claude)
    brain.groq = FakeGroq()
    conv = Conversation()
    assert run(brain.handle("good morning", conv)).intent == "smalltalk"
    assert run(brain.handle("how are you", conv)).intent == "smalltalk"
    r = run(brain.handle("you alright", conv))
    assert r.text == "Oh, not bad at all." and len(brain.groq.calls) == 2   # the third went to Claude


def test_once_claude_has_been_answering_small_talk_stays_with_claude(settings, apis, claude):
    claude.script += [claude_message(claude_text("Because of Rayleigh scattering.")), claude_message(claude_text("Ha, ta."))]
    brain = make_brain(settings, apis, claude)
    brain.groq = FakeGroq()
    conv = Conversation()
    run(brain.handle("why is the sky blue", conv))
    r = run(brain.handle("you're funny", conv))
    assert r.text == "Ha, ta." and not brain.groq.calls


def test_a_pending_question_is_never_small_talk(settings, apis, claude):
    conv = Conversation()
    conv.pending = {"intent": "teach_skill", "name": "x"}
    assert smalltalk.in_a_conversation(conv)
    conv = Conversation(); conv.cooking = "pasta"
    assert smalltalk.in_a_conversation(conv)


def test_the_weather_wording_comes_from_groq_with_the_facts_kept(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.groq = FakeGroq(reply="Bit grim out there: 8 degrees and drizzle around 4 PM.")
    out = run(brain._reword("any chance it rains later", "Right now it's 8 degrees and cloudy. Light rain around 4 PM."))
    assert out == "Bit grim out there: 8 degrees and drizzle around 4 PM." and not claude.requests


def test_weather_wording_that_loses_a_number_keeps_the_original(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.groq = FakeGroq(reply="Chilly and wet later.")
    original = "Right now it's 8 degrees. Light rain around 4 PM."
    assert run(brain._reword("will it rain", original)) == original


def test_weather_wording_falls_back_to_claude_when_groq_is_down(settings, apis, claude):
    claude.script.append(claude_message(claude_text("It's 8 degrees, rain at 4.")))
    brain = make_brain(settings, apis, claude)
    brain.groq = FakeGroq(ok=False)
    assert run(brain._reword("will it rain", "It's 8 degrees. Rain at 4.")) == "It's 8 degrees, rain at 4."
    assert claude.requests


# ---- 1.6: Groq has the same humour and style as Claude ----
def test_groq_and_claude_share_one_voice_word_for_word():
    from buddy import brain, personality
    assert personality.VOICE in brain.SYSTEM_STATIC
    assert personality.VOICE in smalltalk.PERSONA.format(name="Buddy")
    for must in ("dry wit", "teasing", "mock drama", "merely friendly is a miss", "no jokes when they're upset"[:12], "Keep it clean"):
        assert must in smalltalk.PERSONA


def test_assistant_speak_is_not_used_even_if_groq_slips():
    for bad in ("Just a teapot. How can I help?", "Cheers! Anything else you fancy?", "Rest up, let me know if you need me.",
                "Feel free to shout.", "Happy to help, mate."):
        assert not smalltalk.good_reply(bad), bad
    for ok in ("The ceiling, apparently. How's yours?", "Well done, you've earned a nap badge."):
        assert smalltalk.good_reply(ok), ok


def test_small_talk_uses_the_bigger_free_groq_model_by_default(settings):
    assert settings["groq_model"] == "openai/gpt-oss-120b"
