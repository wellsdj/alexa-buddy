"""The brain (Claude Haiku via a fake Anthropic API)."""
import asyncio

from buddy.alarms import AlarmStore
from buddy.brain import Brain, Conversation
from buddy.claude import ClaudeLLM
from buddy.memory import MemoryManager, MemoryStore
from buddy.weather import Weather
from tests.fakes import chat_response, claude_error, claude_message, claude_text, claude_tool


def make_brain(settings, apis, claude):
    http = apis.client()
    llm = ClaudeLLM(settings, claude.client())
    mem = MemoryStore(settings.data_dir / "memory.json")
    alarms = AlarmStore(settings.data_dir / "alarms.json")
    return Brain(settings, llm, alarms, mem, MemoryManager(mem, llm, settings), Weather(settings, http))


def run(coro):
    return asyncio.run(coro)


# ---------- the brain ----------
def test_fast_path_alarm_needs_no_model(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    r = run(brain.handle("hey buddy set an alarm for half seven tomorrow", Conversation()))
    assert r.intent == "alarm" and r.text.startswith("Alarm set for 7:30 AM tomorrow")
    assert claude.requests == [] and len(brain.alarms.list()) == 1


def test_model_action_tool_confirms_without_second_call(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_tool("set_alarm", {"time": "06:45", "repeat": "weekdays", "label": "gym"}))]
    r = run(brain.handle("I need to be up for the gym at quarter to seven on work days", Conversation()))
    assert len(claude.requests) == 1
    assert r.text.startswith("Alarm set for 6:45 AM every weekday.")
    assert brain.alarms.list()[0].label == "gym"
    tools = {t["name"] for t in claude.requests[0]["tools"]}
    assert {"set_alarm", "remember", "forget", "web_search", "think_harder"} <= tools
    assert claude.requests[0]["model"] == "claude-haiku-5-5" and claude.requests[0]["output_config"]["effort"] == "low"


def test_web_search_uses_claude_search(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [
        claude_message(claude_tool("web_search", {"query": "Arsenal score"})),
        claude_message(claude_text("Arsenal won 2-1 on Saturday.")),  # the search itself
        claude_message(claude_text("Arsenal beat Spurs two one on Saturday.")),
    ]
    r = run(brain.handle("how did Arsenal get on", Conversation()))
    assert r.text == "Arsenal beat Spurs two one on Saturday."
    assert claude.requests[1]["tools"][0]["type"].startswith("web_search_")
    result = claude.requests[2]["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and result["content"] == "Arsenal won 2-1 on Saturday."
    assert not apis.chat_requests  # only Claude is asked


def test_a_harder_question_gets_one_sec_and_sonnet(settings, apis, claude):
    """Dec 2026: no more "want me to have a proper think?": Haiku hands it on, Buddy says "one sec", Sonnet answers."""
    brain = make_brain(settings, apis, claude)
    said = []

    async def say(text):
        said.append(text)
    claude.script = [claude_message(claude_tool("think_harder", {"reason": "planning"})),
                     claude_message(claude_text("Here's a proper plan."))]
    r = run(brain.handle("plan my whole week of meals and workouts", Conversation(), {"say": say}))
    assert r.text == "Here's a proper plan." and r.intent == "llm_deep"
    assert said and "one sec" in said[0].lower()
    deep = claude.requests[1]
    assert deep["model"] == "claude-sonnet-5-5" and deep["output_config"]["effort"] == "medium"
    assert "think_harder" not in {t["name"] for t in deep["tools"]}
    from tests.fakes import asked
    assert asked(deep) == "plan my whole week of meals and workouts"


def test_asking_to_think_hard_skips_the_question(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    run(brain.handle("think it through properly: should I get a heat pump", Conversation()))
    assert claude.requests[0]["output_config"]["effort"] == "medium" and claude.requests[0]["model"] == "claude-sonnet-5-5"


def test_off_puts_buddy_to_sleep(settings, apis, claude):
    settings.update({"follow_up": "always"})
    brain = make_brain(settings, apis, claude)
    r = run(brain.handle("hey buddy, off", Conversation()))
    assert {"type": "sleep"} in r.actions and r.text == "" and not r.follow_up  # off quietly
    for said in ("turn yourself off", "go to sleep", "go away", "shut up", "be quiet please",
                 "okay you can turn off now thanks", "that's all, thanks buddy", "bye", "stop listening"):
        assert run(brain.handle(said, Conversation())).intent == "off", said
    assert claude.requests == []


def test_off_words_dont_catch_other_requests(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    for said in ("turn off my alarm", "turn off the lights", "off the top of your head, what's 12 times 12"):
        assert run(brain.handle(said, Conversation())).intent != "off", said


def test_memory_tools_and_clear_needs_confirmation(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    claude.script = [claude_message(claude_tool("remember", {"text": "Sister is called Emma", "category": "people"}))]
    r = run(brain.handle("remember that my sister is called Emma", conv))
    assert r.text == "Got it, I'll remember that." and brain.memory.list()[0].pinned
    # clear_memory without a prior request is refused and the model is told to ask.
    claude.script = [
        claude_message(claude_tool("clear_memory", {"confirmed": True})),
        claude_message(claude_text("Are you sure you want me to forget everything?")),
    ]
    r = run(brain.handle("forget everything", conv))
    assert len(brain.memory) == 1 and r.follow_up
    claude.script = [claude_message(claude_tool("clear_memory", {"confirmed": True}))]
    r = run(brain.handle("yes", conv))
    assert len(brain.memory) == 0 and "wiped" in r.text


def test_system_prompt_has_weather_and_memory(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.memory.add("Allergic to peanuts", pinned=True)
    prompt = run(brain.system_prompt())
    assert "Weather in Richmond, London: now 14°C" in prompt
    assert "#1 Allergic to peanuts." in prompt


def test_memory_readout_and_paging(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    for name in ["Emma", "Oliver", "Priya", "Tom", "Sam", "Jess", "Ravi", "Lucy"]:
        brain.memory.add(f"Has a friend called {name}")
    conv = Conversation()
    r = run(brain.handle("what's in your memory", conv))
    assert r.text.startswith("I remember 8 things") and r.follow_up
    r = run(brain.handle("keep going", conv))
    assert "Number 7" in r.text and claude.requests == []


def test_markdown_is_stripped_for_speech(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("**Sure!** Here are some ideas:\n- Pasta\n- Curry 🍛 https://x.y"))]
    r = run(brain.handle("dinner ideas?", Conversation()))
    assert r.text == "Sure! Here are some ideas: Pasta Curry"


def test_no_key_gives_helpful_message(tmp_path, apis, claude):
    from buddy.config import Settings
    brain = make_brain(Settings(tmp_path), apis, claude)
    r = run(brain.handle("tell me a joke", Conversation()))
    assert "Claude API key" in r.text and not claude.requests


def test_out_of_credit_says_so(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_error(400, "invalid_request_error", "Your credit balance is too low.")]
    r = run(brain.handle("tell me a joke", Conversation()))
    assert "out of credit" in r.text
    run(brain.handle("another joke", Conversation()))
    assert len(claude.requests) == 1  # it doesn't keep hammering the API


def test_quick_prompt_is_short_and_split_for_caching(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.memory.add("Allergic to peanuts", pinned=True)
    run(brain.handle("tell me a joke", Conversation()))
    system = claude.requests[0]["system"]
    assert system[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"} and "Now:" not in system[0]["text"]
    from tests.fakes import told
    # What changes every turn (the clock, what's remembered) comes with the newest line, behind the chat, so the tools,
    # the rules and the chat before it can all be reused.
    assert len(system) == 1 and "Now:" in told(claude.requests[0]) and "#1 Allergic to peanuts." in told(claude.requests[0])
    # The unchanging part is cached, so a list of skills is cheap. 6500 since Dec 2026: rules for using the whole
    # conversation (never re-asking, guessing past mishearings) were worth the extra. 6900: guessing harder at misheard
    # words, and knowing there's no Spotify. 7600: being properly funny (asked for). 7700: Buddy owns its alarms (never "was never set").
    # 7900 (22 Dec): what the <context> block is.
    assert len(system[0]["text"]) < 7900
