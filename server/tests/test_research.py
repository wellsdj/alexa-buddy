"""23 Dec 2026, from a real morning: he changed what he wanted and got the old results back; "Actually, I've double-checked that" and then
the same answer again; and look-ups that went on too long. (The lines here are made up in the same shape.)"""
import asyncio
import json

import numpy as np
import pytest

from buddy import closers, research
from buddy.brain import Conversation
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_streaming import StreamingClaude, sse, streamed_hub


def looked_up(said="find me a good climbing wall", query="best climbing wall Leeds", found="Rock City: 12 metres, 9 pounds."):
    r = research.Research()
    r.after(said, "Rock City.", [(query, found)])
    return r


@pytest.mark.parametrize("line", [
    "No, can you find one in like more central Leeds, a bit better than that", "I want um more than nine routes, same kind of quality",
    "I don't want the one in Horsforth, I want one in the centre.", "Yes, look again, look deeper", "Is there one with a cafe in Headingley?",
    "What about in York?", "something cheaper", "I told you, not in Horsforth, and with at least 12 routes", "find another one",
    "I'd rather have somewhere quieter", "Anywhere closer?"])
def test_a_changed_request_means_a_new_search(line):
    assert looked_up().changes(line), line
    assert not research.Research().changes(line), "nothing was being looked up"


@pytest.mark.parametrize("line", [
    "How many routes is that, sorry?", "What was the first one?", "What's it called again?", "is it indoors?", "How much is it?", "thanks", "Okay, sounds good", "Say that one more time.",
    "Set an alarm for at least ten minutes time", "Play something else", "remind me to look again tomorrow", "Which one was that?", "I want to go to bed"])
def test_a_question_about_what_was_found_doesnt(line):
    assert not looked_up().changes(line), line


def test_the_new_search_carries_everything_he_said():
    r = looked_up()
    r.after("I want one with a cafe", "Depot.", [("climbing wall Leeds cafe", "Depot has a cafe.")])
    q = r.full_query("climbing wall central Leeds", "not in Horsforth")
    for bit in ("find me a good climbing wall", "I want one with a cafe", "not in Horsforth", "Depot."):
        assert bit in q
    assert r.full_query("who won the cricket", "who won the cricket") == "who won the cricket"  # something else altogether
    r.after("who won the cricket", "England.", [("who won the cricket", "England won.")])
    assert r.asked == ["who won the cricket"]


def test_it_is_forgotten_after_a_while(monkeypatch):
    r = looked_up()
    assert "Rock City" in r.context("how high is it?") and "search now" not in r.context("how high is it?")
    assert "search now" in r.context("find a cheaper one")
    r.t -= research.KEEP_S + 1
    assert r.context("how high is it?") == "" and not r.changes("find a cheaper one")


def tool_sse(name, args):
    def ev(kind, d):
        return f"event: {kind}\ndata: {json.dumps(d)}\n\n"
    return (ev("message_start", {"type": "message_start", "message": {
        "id": "m", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": [], "stop_reason": None,
        "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}})
        + ev("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t1", "name": name, "input": {}}})
        + ev("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps(args)}})
        + ev("content_block_stop", {"type": "content_block_stop", "index": 0})
        + ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 5}})
        + ev("message_stop", {"type": "message_stop"}))


def talk(settings, script, line):
    claude = StreamingClaude()
    claude.script = [(lambda body, x=x: x) if isinstance(x, str) else x for x in script]
    hub, s, board, apis = streamed_hub(settings, claude)
    hub.brain.research = looked_up()
    apis.transcripts = [line]
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5))
    return hub, claude


def test_an_answer_from_the_old_results_is_never_said(settings):
    """Claude answers from what it had: that isn't spoken, it's sent back to search, and the new answer is."""
    hub, claude = talk(settings, [
        sse(["Rock City is still the best one. ", "I'd need to look again, so tell me if you'd like me to."]),
        tool_sse("web_search", {"query": "climbing wall Leeds city centre"}),
        claude_message(claude_text("Depot, in the centre, 11 pounds.")),
        sse(["Depot, right in the centre. ", "It's 11 pounds."])], "can you find one in more central Leeds")
    said = " ".join(hub.tts.said)
    assert "Depot, right in the centre." in said and "Rock City" not in said and "look again" not in said
    search = str(claude.requests[2]["messages"])
    assert "find me a good climbing wall" in search and "more central Leeds" in search


def test_one_reminder_is_enough(settings):
    """Still no search after being told: then the line wasn't about that, and its answer is said."""
    hub, claude = talk(settings, [sse(["Old answer."]), sse(["Rock City has two walls."])], "is there one with two walls")
    assert "Rock City has two walls." in " ".join(hub.tts.said) and "Old answer." not in " ".join(hub.tts.said)
    assert len(claude.requests) == 2


def test_a_look_up_is_short_and_doesnt_ask_to_carry_on(settings):
    hub, claude = talk(settings, [
        tool_sse("web_search", {"query": "climbing wall Leeds cheap"}), claude_message(claude_text("Lots.")),
        sse(["Depot is cheapest. ", "It's 11 pounds. ", "It has a cafe. ", "Rock City is dearer at a full 19 pounds. ", "Check the journey before you go."])],
        "find a cheaper one")
    said = " ".join(hub.tts.said)
    assert "It has a cafe." in said and "dearer" not in said and "journey" not in said and "carry on" not in said
    assert "dearer" in hub.conv.interrupted  # there if he says "carry on"


def test_look_deeper_looks_harder(settings, claude):
    from buddy.claude import ClaudeLLM
    settings.set_secret("ANTHROPIC_API_KEY", "sk-ant-test")
    claude.script = [claude_message(claude_text("x")), claude_message(claude_text("x"))]
    llm = ClaudeLLM(settings, claude.client())
    asyncio.run(llm.web_search("a"))
    asyncio.run(llm.web_search("a", deeper=True))
    assert [r["tools"][0]["max_uses"] for r in claude.requests] == [3, 6]
    assert research.deeper("look deeper") and not research.deeper("find a cheaper one")


@pytest.mark.parametrize("line", [
    "I'll look for a more central climbing place that beats Rock City on quality.",
    "I'll look for a central climbing place with more than nine routes, the same quality as Rock City, and not too busy."])
def test_what_it_is_about_to_look_for_isnt_said(line):
    assert closers.is_narration(line)


def test_nothing_is_ever_double_checked_out_loud():
    from pathlib import Path
    code = "".join(p.read_text() for p in (Path(__file__).parents[1] / "buddy").glob("*.py"))
    assert "I've double-checked that. \"" not in code and "check_after(" not in code
