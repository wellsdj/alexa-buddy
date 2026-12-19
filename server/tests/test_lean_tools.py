"""Buddy shows Claude only the tools a request needs, and Claude can always ask for the rest (toolkit.py)."""
import asyncio

from buddy import toolkit
from buddy.brain import Conversation
from buddy.skills import TOOLS
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_claude import make_brain


def run(coro):
    return asyncio.run(coro)


def names(body):
    return [t["name"] for t in body["tools"]]


def test_every_tool_is_reachable():
    """A new tool must be put in the core or a group, or Claude could never be shown it."""
    assert toolkit.grouped_names() == {t["function"]["name"] for t in TOOLS}
    assert not (set(toolkit.CORE) & {n for _, ns, _ in toolkit.GROUPS.values() for n in ns})


def test_an_everyday_request_sends_far_fewer_tokens():
    tools, shown = toolkit.select(TOOLS, "what's the weather tomorrow", [])
    assert shown == [] and toolkit.tokens(tools) < 0.55 * toolkit.tokens(TOOLS)
    assert [t["function"]["name"] for t in tools][-1] == "more_tools"
    assert "go_online" not in [t["function"]["name"] for t in tools]


def test_words_in_the_request_bring_their_group():
    assert toolkit.groups_for("book a tennis court online", []) == ["online"]
    assert "messages" in toolkit.groups_for("text my dad that I'm late", [])
    assert "device" in toolkit.groups_for("change the wifi", [])
    assert toolkit.groups_for("set a timer for ten minutes", []) == []


def test_a_group_stays_for_the_follow_up():
    assert toolkit.groups_for("yes please", ["online"]) == ["online"]


def test_the_core_is_cached_and_the_request_is_trimmed(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("Dry all day."))]
    run(brain.handle("is the match worth watching tomorrow", Conversation()))
    body = claude.requests[0]
    assert "go_online" not in names(body) and "more_tools" in names(body) and "get_weather" in names(body)
    marked = [t["name"] for t in body["tools"] if t.get("cache_control")]
    assert marked == ["more_tools"] and body["tools"][-1]["name"] == "more_tools"


def test_claude_can_ask_for_a_hidden_group(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    claude.script = [claude_message(claude_tool("more_tools", {"group": "device"}, id="t1")),
                     claude_message(claude_text("Sorted."))]
    reply = run(brain.handle("could you handle that for me", conv))
    first, second = claude.requests
    assert "get_settings" not in names(first) and "get_settings" in names(second)
    result = second["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and "get_settings" in result["content"]
    assert reply.text == "Sorted." and conv.loaded_tools == ["device"]


def test_a_bad_group_name_is_answered_not_crashed(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_tool("more_tools", {"group": "nonsense"}, id="t1")),
                     claude_message(claude_text("Ah well."))]
    reply = run(brain.handle("could you handle that for me", Conversation()))
    assert reply.text == "Ah well." and "No such group" in claude.requests[1]["messages"][-1]["content"][0]["content"]


def test_the_follow_up_still_has_the_tools(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    claude.script = [claude_message(claude_text("Which court?")), claude_message(claude_text("Booked."))]
    run(brain.handle("book a tennis court online", conv))
    run(brain.handle("the second one", conv))
    assert "go_online" in names(claude.requests[0]) and "go_online" in names(claude.requests[1])


def test_switching_it_off_sends_everything_as_before(settings, apis, claude):
    settings.update({"lean_tools": False})
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("Dry."))]
    run(brain.handle("is the match worth watching tomorrow", Conversation()))
    body = claude.requests[0]
    assert "go_online" in names(body) and "more_tools" not in names(body) and not any(
        t.get("cache_control") for t in body["tools"])


def test_sci_fi_tools_stay_hidden_when_sci_fi_is_off(settings, apis, claude):
    settings.update({"sci_fi": False})
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("Right."))]
    run(brain.handle("research this online and compare the options in the background", Conversation()))
    got = names(claude.requests[0])
    assert "go_online" in got and "in_background" not in got


def test_everyday_chat_does_not_pull_in_the_online_tools():
    for line in ["is it going to rain", "what's going on", "is the match worth watching tomorrow"]:
        assert toolkit.groups_for(line, []) == [], line
    assert toolkit.groups_for("how's the job going", []) == ["online", "jobs"]


def test_sci_fi_tools_are_always_offered_while_it_is_on():
    tools, _ = toolkit.select(TOOLS, "tell me about octopuses", [], always=("in_background", "plan_day", "mac"))
    got = [t["function"]["name"] for t in tools]
    assert {"in_background", "plan_day", "mac"} <= set(got) and got.index("more_tools") < got.index("mac")
