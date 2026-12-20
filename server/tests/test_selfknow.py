"""Buddy knows about itself and can be told which model to use (Dec 2026: "Buddy doesn't really know much about
itself, like what model it used for that thing it just said. It can't choose which model it uses very well")."""
import asyncio
import time
from datetime import datetime

import pytest

from buddy import intents, selfknow
from buddy.brain import Conversation
from buddy.tuning import change
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_claude import make_brain

run = asyncio.run


@pytest.mark.parametrize("said, name, args", [
    ("What model did you use for that?", "model_last", {}),
    ("Which model was that?", "model_last", {}),
    ("Um, what AI model did you use?", "model_last", {}),
    ("Who answered that?", "model_last", {}),
    ("Was that Haiku or Sonnet?", "model_last", {}),
    ("What model are you using?", "model_setup", {}),
    ("Which model are you on right now?", "model_setup", {}),
    ("What AI are you?", "model_setup", {}),
    ("Use Sonnet for that.", "model_choose", {"model": "sonnet", "scope": "once"}),
    ("Answer that again with Sonnet.", "model_choose", {"model": "sonnet", "scope": "once"}),
    ("Hey buddy, use high coo for that please", "model_choose", {"model": "haiku", "scope": "once"}),
    ("Use the big brain for this one", "model_choose", {"model": "sonnet", "scope": "once"}),
    ("Use Sonnet for the rest of this chat.", "model_choose", {"model": "sonnet", "scope": "chat"}),
    ("Switch to Sonnet.", "model_choose", {"model": "sonnet", "scope": "chat"}),
    ("Always use Sonnet.", "model_choose", {"model": "sonnet", "scope": "always"}),
    ("From now on use Sonnet", "model_choose", {"model": "sonnet", "scope": "always"}),
    ("Back to Haiku.", "model_choose", {"model": "haiku", "scope": "reset"}),
    ("Use the normal model again", "model_choose", {"model": "haiku", "scope": "reset"}),
    ("Can you use Opus for that?", "model_choose", {"model": "opus", "scope": "once"}),
])
def test_ways_of_asking_about_and_choosing_the_model(said, name, args):
    it = intents.match(said, datetime.now())
    assert it is not None and it.name == name and it.args == args, (said, it)
    assert intents.instant(name, said)


@pytest.mark.parametrize("said", [
    "use sonnet to write me a poem about cats",  # a request as well: Claude does both (choose_model, then the poem)
    "play sonnet 18", "use the timer", "switch to the jazz playlist", "try again", "back to normal",
    "use your big brain",  # that's "think harder about it", as before
])
def test_other_things_are_left_alone(said):
    it = intents.match(said, datetime.now())
    assert it is None or it.name not in ("model_last", "model_setup", "model_choose"), (said, it)


def test_it_says_which_model_really_answered_without_asking_claude(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    claude.script = [claude_message(claude_text("Paris is the capital of France."))]
    run(brain.handle("tell me something about France, the capital", conv))
    r = run(brain.handle("What model did you use for that?", conv))
    assert "Claude Haiku 5.5" in r.text and "everyday" in r.text and len(claude.requests) == 1


def test_a_quick_command_says_no_model_was_used(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    run(brain.handle("set a timer for ten minutes", conv))
    r = run(brain.handle("which model was that?", conv))
    assert "didn't use an AI model" in r.text and not claude.requests


def test_use_sonnet_for_that_answers_the_last_question_again_with_sonnet(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    claude.script = [claude_message(claude_text("It's about the size of a car.")),
                     claude_message(claude_text("A fuller answer from Sonnet."))]
    run(brain.handle("how big is the biggest jellyfish ever found", conv))
    r = run(brain.handle("Use Sonnet for that.", conv))
    assert claude.requests[0]["model"] == "claude-haiku-5-5" and claude.requests[1]["model"] == "claude-sonnet-5-5"
    assert r.text == "A fuller answer from Sonnet."
    last = claude.requests[1]["messages"][-1]["content"]
    assert "biggest jellyfish" in (last if isinstance(last, str) else last[0]["text"])
    assert conv.model_choice is None  # just that once
    r = run(brain.handle("what model did you use for that?", conv))
    assert "Claude Sonnet 5.5" in r.text and "you asked for it" in r.text


def test_sonnet_for_the_rest_of_the_chat_then_it_wears_off(settings, apis, claude, monkeypatch):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    r = run(brain.handle("Use Sonnet for the rest of this chat.", conv))
    assert "Sonnet" in r.text and not claude.requests
    claude.script = [claude_message(claude_text("Sure.")), claude_message(claude_text("Sure."))]
    run(brain.handle("tell me a fact about owls and their eyes", conv))
    assert claude.requests[-1]["model"] == "claude-sonnet-5-5"
    assert "for this chat" in run(brain.handle("which model was that", conv)).text
    real = time.time
    monkeypatch.setattr(selfknow.time, "time", lambda: real() + selfknow.CHAT_CHOICE_S + 5)
    run(brain.handle("tell me a fact about owls and their ears", conv))
    assert claude.requests[-1]["model"] == "claude-haiku-5-5"


def test_always_use_sonnet_changes_the_setting_and_back_to_haiku_undoes_it(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    r = run(brain.handle("Always use Sonnet.", conv))
    assert settings["claude_fast_model"] == "claude-sonnet-5-5" and "three times the price" in r.text
    run(brain.handle("Back to Haiku.", conv))
    assert settings["claude_fast_model"] == "claude-haiku-5-5" and settings["claude_smart_model"] == "claude-sonnet-5-5"


@pytest.mark.parametrize("said, why", [("Use Opus for that.", "only use Haiku and Sonnet"),
                                        ("Always use Groq.", "nothing personal")])
def test_models_it_must_not_use_are_turned_down_kindly(settings, apis, claude, said, why):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    r = run(brain.handle(said, conv))
    assert why in r.text and settings["claude_fast_model"] == "claude-haiku-5-5" and not claude.requests


def test_claude_can_switch_model_mid_answer_with_its_tool(settings, apis, claude):
    """"Use Sonnet and write me a poem about cats": Claude picks Sonnet, and Sonnet writes the poem."""
    brain, conv = make_brain(settings, apis, claude), Conversation()
    claude.script = [claude_message(claude_tool("choose_model", {"model": "sonnet", "scope": "this_answer"})),
                     claude_message(claude_text("Soft paws on the windowsill..."))]
    r = run(brain.handle("use sonnet to write me a poem about cats", conv))
    assert [q["model"] for q in claude.requests] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert r.text.startswith("Soft paws") and conv.turns[-1]["model"] == "claude-sonnet-5-5"


def test_about_me_gives_claude_the_real_facts(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    claude.script = [claude_message(claude_text("Okay."))]
    run(brain.handle("tell me a joke about penguins please", conv))
    facts = selfknow.fact_sheet(brain, conv)
    for bit in ("Claude Haiku 5.5", "Claude Sonnet 5.5", "Parakeet", "TitaNet", "ESP32-S3", "never Opus",
                "penguins", "version 2.0", "choose_model:", "about_me:"):
        assert bit in facts, bit
    assert selfknow.fact_sheet(brain, conv, "models").startswith("MODELS")


def test_the_model_settings_only_take_haiku_or_sonnet(settings):
    assert change(settings, "claude_fast_model", "claude-sonnet-5-5")[0]
    assert not change(settings, "claude_fast_model", "claude-opus-5-5")[0]
    assert settings["claude_fast_model"] == "claude-sonnet-5-5"
