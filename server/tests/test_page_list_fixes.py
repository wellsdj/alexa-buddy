"""The "what's next" list, after the 20 Dec 2026 chat where five things were added by voice and it went wrong:

* Buddy said "Added to what's next" twice when nothing had been saved (the check didn't know "the page"),
  and said the false claim out loud before the check caught it ("...Sorry, I hadn't actually done that").
* One item went on twice; another's last words were cut off mid-word ("...and check the p").
* "Read out the list" read two items and "five more", never the ones just added.
* "Add something to the list" made Buddy guess, instead of asking what.
* Answers ended with "What can I do for you?", so Buddy sat waiting for a reply nobody needed to give.
"""
import asyncio
import json
from datetime import datetime

import numpy as np
import pytest

from buddy import closers, honesty, intents
from buddy.brain import Conversation
from buddy.progress import AlreadyThere, ProgressBoard, _clip, same_idea
from buddy.speech import SpeechStream
from tests.fakes import claude_message, claude_text, claude_tool
from tests.test_claude import make_brain
from tests.test_streaming import StreamingClaude, sse, streamed_hub


NOW = datetime(2026, 12, 20, 10, 0)


def run(coro):
    return asyncio.run(coro)


# ---------- claims about the page ----------
@pytest.mark.parametrize("reply, asked", [
    ("Added to what's next: Buddy waits for replies it doesn't need. It's on the page.", "can you add that one too?"),
    ("Added it to the website.", "put that on the website"),
    ("Done, that's now on your page.", "add the lights thing"),
    ("I've put it on the progress page.", "could you put the stocks one on the page"),
    ("Saved to the plan.", "add it to the plan"),
])
def test_claims_about_the_page_are_caught_when_nothing_ran(reply, asked):
    assert honesty.unbacked_claim(reply, [], asked) is not None
    assert honesty.unbacked_claim(reply, ["progress({}) -> Added, number 9 on what's next: X."], asked) is None


def test_a_question_about_the_past_is_still_left_alone():
    assert honesty.unbacked_claim("Yes, I added that to the page.", [], "did you add the lights one?") is None
    assert honesty.unbacked_claim("Noted, sounds good.", [], "it's a nice day") is None


# ---------- a false claim is never said out loud ----------
def stream(log, asked="add that to the page"):
    s = SpeechStream(None)
    s.claim_gate = honesty.ClaimGate(lambda: log, asked)
    return s


def said(s):
    out = []
    while not s.queue.empty():
        out.append(s.queue.get_nowait())
    return out


def test_an_unbacked_claim_is_held_back_then_dropped():
    log = []
    s = stream(log)
    s.feed("Added to what's next: the lights thing. It's on the page. ")
    s.round_written()
    assert said(s) == []          # nothing about "added" has gone to the voice
    s.claim_gate.drop()
    s.feed("Okay, adding it now. ")
    s.round_written()
    assert said(s) == ["Okay, adding it now."]


def test_a_held_claim_is_said_once_the_tool_has_really_run():
    log = []
    s = stream(log)
    s.feed("Sure thing. Added it to the page. ")
    s.round_written()
    assert said(s) == ["Sure thing."]
    log.append("progress({}) -> Added, number 9 on what's next: Lights.")
    s.claim_gate.release()
    assert said(s) == ["Added it to the page."]


def sse_tool(name, args, model="claude-haiku-5-5"):
    """A streamed reply that calls a tool."""
    def ev(kind, data):
        return f"event: {kind}\ndata: {json.dumps(data)}\n\n"
    body = ev("message_start", {"type": "message_start", "message": {
        "id": "msg_2", "type": "message", "role": "assistant", "model": model, "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1}}})
    body += ev("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {
        "type": "tool_use", "id": "toolu_9", "name": name, "input": {}}})
    body += ev("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {
        "type": "input_json_delta", "partial_json": json.dumps(args)}})
    body += ev("content_block_stop", {"type": "content_block_stop", "index": 0})
    body += ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                                 "usage": {"output_tokens": 12}})
    body += ev("message_stop", {"type": "message_stop"})
    return lambda request_body: body


def test_a_false_claim_is_never_said_out_loud_in_a_real_turn(settings):
    # The 20 Dec chat, replayed: Claude said it had added the item before anything ran.
    claude = StreamingClaude()
    claude.script = [sse(["Added to what's next: Lights flicker at night. ", "It's on the page."]),
                     sse_tool("progress", {"action": "add_next", "title": "Lights flicker at night"}),
                     sse(["Done, number 1 on what's next."]),
                     claude_message(claude_text('{"verdict": "correct", "why": "ok"}'))]
    hub, s, board, apis = streamed_hub(settings, claude)
    apis.transcripts = ["oh and the lights flicker at night, can you pop that on the website as well?"]
    asyncio.run(hub.process_audio(s, np.zeros(32000, np.int16), 1.5))
    said_aloud = " ".join(hub.tts.said)
    assert "It's on the page" not in said_aloud and "Added to what's next" not in said_aloud
    assert "Sorry, I hadn't" not in said_aloud
    assert "Done, number 1 on what's next." in said_aloud
    assert [i["title"] for i in hub.brain.progress.public()["next"]] == ["Lights flicker at night"]
    nudge = claude.requests[1]["messages"][-1]["content"]
    nudge = nudge if isinstance(nudge, str) else json.dumps(nudge)
    assert "no tool ran" in nudge and "Don't apologise" in nudge


# ---------- filler on the end ----------
@pytest.mark.parametrize("line", ["What can I do for you?", "Anything else?", "What's on your mind, mate?",
                                  "How can I help today?", "So, what's the plan?", "Anything else I can help with?"])
def test_filler_closers_are_recognised(line):
    assert closers.is_filler(line)


@pytest.mark.parametrize("line", ["What time should I set it for?", "Which one, the red or the blue?",
                                  "What's next on the list is the lights.", "Do you want the long version?"])
def test_real_questions_are_not_filler(line):
    assert not closers.is_filler(line)


def test_filler_is_dropped_but_a_reply_is_never_emptied():
    assert closers.drop_filler("It's 3 degrees and dry. What can I do for you?") == "It's 3 degrees and dry."
    assert closers.drop_filler("Anything else?") == "Anything else?"
    assert closers.asks("Sure. What time should I set it for?")
    assert not closers.asks("It's dry. Anything else?")
    assert closers.offers("Want me to read the rest?") and not closers.asks("Want me to read the rest?")


def test_a_streamed_answer_doesnt_say_its_filler_line():
    s = SpeechStream(None)
    s.feed("Nice one, the build passed. What can I do for you next? ")
    s.end()
    assert [x for x in said(s) if x] == ["Nice one, the build passed."] and s.dropped_filler == 1


def test_an_answer_ending_in_filler_doesnt_wait_for_a_reply(settings, apis, claude):
    settings.update({"follow_up": "questions"})
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("Glad you liked it! What's on your mind?"))]
    reply = run(brain.handle("that was a really good joke", Conversation()))
    assert reply.text == "Glad you liked it!" and not reply.follow_up


def test_a_real_question_still_waits_for_the_answer(settings, apis, claude):
    settings.update({"follow_up": "questions"})
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("I can do that. Which day do you mean, Saturday or Sunday?"))]
    reply = run(brain.handle("book me in for tennis at the weekend", Conversation()))
    assert reply.follow_up


def test_an_offer_gets_soft_listening_not_the_light(settings, apis, claude):
    settings.update({"follow_up": "questions"})
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("That's the gist of it. Want me to go into the details?"))]
    reply = run(brain.handle("tell me about black holes", Conversation()))
    assert not reply.follow_up and reply.soft


# ---------- the list itself ----------
def test_the_same_thing_twice_isnt_added_twice(tmp_path):
    b = ProgressBoard(tmp_path)
    b.add("next", "The kitchen timer is too quiet")
    with pytest.raises(AlreadyThere) as e:
        b.add("next", "The kitchen timer is too quiet", "the retry")
    assert e.value.n == 1 and len(b.public()["next"]) == 1
    b.add("next", "Buddy waits for replies it doesn't need")  # a different idea is fine
    assert len(b.public()["next"]) == 2


def test_same_idea_needs_real_overlap():
    assert same_idea({"title": "The start sound plays twice"}, "Start sound plays twice when woken")
    assert not same_idea({"title": "Google Maps navigation and stocks"}, "Stocks on the morning brief")


def test_long_text_is_cut_at_a_word_not_mid_word(tmp_path):
    assert _clip("then wait until the user confirms it, and check the page", 50) == "then wait until the user confirms it, and check"
    b = ProgressBoard(tmp_path)
    long = "Buddy should only say it added something after the tool confirms it, and check the page afterwards"
    i = b.add("next", "Honest adding", effect=long)
    assert i["effect"] == long  # 160 characters now, not 80
    assert i["n"] == 1 and "n" not in b.public()["next"][0]  # the number is for saying, not saved


def test_reading_the_list_reads_every_one_they_added(tmp_path):
    b = ProgressBoard(tmp_path)
    for t in ("Seed one", "Seed two", "Seed three", "Seed four"):
        b.add("next", t, no="1")
    for t in ("Maps and stocks", "Timer too quiet", "Brighter night light", "Bigger text on the page"):
        b.add("next", t)
    said_ = b.read_next()
    assert said_.startswith("There are 8 things on what's next.")
    for t in ("Maps and stocks", "Timer too quiet", "Brighter night light", "Bigger text on the page"):
        assert t in said_
    assert "and 1 more" in said_


# ---------- "add something to the list": ask, then save what's said ----------
@pytest.mark.parametrize("words, generic", [
    ("add something to the progress page for what's next", False),
    ("add something to the progress page", False),
    ("add one more thing to what's next", False),
    ("can you add one more thing to the list", True),
    ("i'd like you to add something to the website", False),
])
def test_asking_to_add_without_saying_what_is_understood(words, generic):
    it = intents.match(words, NOW)
    assert it.name == "progress" and it.args["what"] == "ask" and it.args.get("generic") == generic


@pytest.mark.parametrize("words", ["add milk to my list", "add something to my shopping list",
                                   "add eggs to the shopping list"])
def test_other_lists_are_left_alone(words):
    it = intents.match(words, NOW)
    assert it is None or it.name != "progress"


def test_read_out_the_list_is_understood():
    it = intents.match("read out what's on the list", NOW)
    assert it.name == "progress" and it.args["what"] == "read" and it.args["generic"]


def test_add_something_asks_then_saves_the_next_thing_said(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    first = run(brain.handle("add something to the progress page for what's next", conv))
    assert first.follow_up and "?" in first.text and not brain.progress.public()["next"]
    claude.script = [claude_message(claude_text(
        '{"title": "The timer sound should be louder", "text": "The timer is hard to hear in the kitchen."}'))]
    second = run(brain.handle("um the new item is that the timer sound should be louder because I can't hear it in the kitchen",
                              conv))
    nxt = brain.progress.public()["next"]
    assert [i["title"] for i in nxt] == ["The timer sound should be louder"]
    assert second.text == "Added, number 1 on what's next: The timer sound should be louder."


def test_a_big_plan_request_is_marked_on_the_item(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    run(brain.handle("add something to the progress page", conv))
    claude.script = [claude_message(claude_text('{"title": "Smarter timers", "text": "Timers that know what they are for."}'))]
    reply = run(brain.handle("make the timers smarter, and we need a big plan written for it first",
                             conv))
    item = brain.progress.public()["next"][0]
    assert item["needs"] == "A big plan from Claude first" and "big plan" in item["text"]
    assert "needing a big plan" in reply.text


def test_i_cant_remember_keeps_it_open_and_never_mind_closes_it(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    run(brain.handle("add one more thing to the progress page", conv))
    wait = run(brain.handle("hang on, I can't remember", conv))
    assert conv.pending and conv.pending.get("intent") == "progress_add" and not brain.progress.public()["next"]
    assert "rush" in wait.text or "time" in wait.text
    assert run(brain.handle("never mind", conv)).text == "Okay, nothing added."
    assert not brain.progress.public()["next"]


def test_yeah_i_know_then_the_item_adds_it(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    conv = Conversation()
    run(brain.handle("add something to the progress page", conv))
    claude.script = [claude_message(claude_text('{"title": "Lights flicker at night", "text": "They flicker."}'))]
    reply = run(brain.handle("yeah I know, the lights flicker at night", conv))
    assert reply.text.startswith("Added, number 1")


def test_a_duplicate_by_voice_says_so(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    brain.progress.add("next", "The kitchen timer is too quiet")
    conv = Conversation()
    run(brain.handle("add something to the progress page", conv))
    claude.script = [claude_message(claude_text('{"title": "The kitchen timer is too quiet", "text": "x"}'))]
    reply = run(brain.handle("The kitchen timer is too quiet", conv))  # said again after a pause
    assert "already on the page, number 1" in reply.text and len(brain.progress.public()["next"]) == 1


def test_the_list_with_no_website_talk_isnt_the_website(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_text("Which list do you mean?"))]
    run(brain.handle("add one more thing to the list", Conversation()))
    assert claude.requests  # Claude was asked: Buddy didn't assume it meant the website
