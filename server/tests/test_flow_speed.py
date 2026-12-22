"""The flow, part 1 (22 Dec 2026): nothing is waited for that could happen alongside, and nothing is done until it's sure."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import numpy as np

from buddy import headstart
from buddy.brain import READ_ONLY, SEND_MESSAGES, TOOLS, Conversation, send_from
from buddy.claude import convert_messages
from tests.fakes import asked, claude_message, claude_text, claude_tool
from tests.test_claude import make_brain
from tests.test_streaming import StreamingClaude, sse

run = asyncio.run


# ---------- the prompt: everything before the newest line is reused ----------
def test_the_changing_part_sits_behind_the_chat():
    system, out = convert_messages([
        {"role": "system", "content": "rules", "cache": True}, {"role": "system", "content": "Now: 5pm"},
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "what now", "turn": True}])
    assert [b["text"] for b in system] == ["rules"]
    assert "Now: 5pm" in out[-1]["content"][0]["text"] and out[-1]["content"][1]["text"] == "what now"
    assert "cache_control" in str(out[-2])  # the chat up to here is kept for next time
    assert "Now" not in str(out[:-1])


def test_the_tools_never_change_from_one_question_to_the_next(settings, apis, claude):
    brain, conv = make_brain(settings, apis, claude), Conversation()
    for line in ("tell me a joke about otters", "what do you make of the shares this week, honestly",
                 "how long does it take to get to brighton by train do you think"):
        run(brain.handle(line, conv))
    lists = [[t["name"] for t in r["tools"]] for r in claude.requests]
    assert len(lists) >= 3 and all(x == lists[0] for x in lists)
    assert "more_tools" not in lists[0]
    assert "cache_control" in claude.requests[0]["tools"][-1]


def test_the_chat_that_is_sent_starts_at_the_same_place_for_ten_lines():
    starts = [send_from(n) for n in range(SEND_MESSAGES + 1, SEND_MESSAGES + 11)]
    assert len(set(starts)) == 1 and send_from(SEND_MESSAGES) == 0
    assert all(0 < n - send_from(n) <= SEND_MESSAGES for n in range(1, 200))


def test_every_look_up_only_tool_is_real():
    names = {t["function"]["name"] for t in TOOLS}
    assert not {n for n in READ_ONLY if n not in names} - {"convert", "alarm_history"}


# ---------- nothing happens until it's sure it was asked ----------
async def says(answer: bool, after: float = 0.0) -> bool:
    await asyncio.sleep(after)
    return answer


def test_an_alarm_isnt_set_for_words_meant_for_someone_else(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    claude.script = [claude_message(claude_tool("set_timer", {"minutes": 5}))]

    async def go(answer):
        return await brain.handle("we should probably leave in about five minutes, set something going", Conversation(),
                                  {"for_me": asyncio.create_task(says(answer, 0.05))})
    r = run(go(False))
    assert r.intent == "not_for_you" and not brain.alarms.upcoming()


def test_a_quick_rule_waits_for_the_answer_too(settings, apis, claude):
    brain = make_brain(settings, apis, claude)

    async def go(answer):
        return await brain.handle("set a timer for 5 minutes", Conversation(),
                                  {"for_me": asyncio.create_task(says(answer, 0.05))})
    assert run(go(False)).intent == "not_for_you" and not brain.alarms.upcoming()
    run(go(True))
    assert len(brain.alarms.upcoming()) == 1


# ---------- several look-ups at once ----------
def test_two_look_ups_happen_together(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    going, most = 0, 0

    async def slow(name, args, conv, ctx):
        nonlocal going, most
        going += 1
        most = max(most, going)
        await asyncio.sleep(0.05)
        going -= 1
        return "fine", None, []
    brain._run_tool = slow
    claude.script = [claude_message(claude_tool("get_weather", {}, id="a"), claude_tool("list_alarms", {}, id="b")),
                     claude_message(claude_text("All good."))]
    assert run(brain.handle("I'm wondering whether I should cycle or take the bus tomorrow, considering when I'm getting up", Conversation())).text == "All good."
    assert most == 2
    assert [b["tool_use_id"] for b in claude.requests[1]["messages"][-1]["content"]][:2] == ["a", "b"]


# ---------- the head start ----------
def test_a_head_start_is_used_only_for_the_same_question():
    async def go():
        async def ask(on_text):
            on_text("Hel")
            await asyncio.sleep(0.02)
            on_text("lo")
            return "Hello"
        said = []
        h = headstart.HeadStart("same", ask)
        await asyncio.sleep(0.01)
        task = h.take("same", said.append)
        assert await task == "Hello" and said == ["Hel", "lo"]
        other = headstart.HeadStart("same", ask)
        assert other.take("different", said.append) is None
        await asyncio.sleep(0.01)
        assert other.task.cancelled() and said == ["Hel", "lo"]
    run(go())


def test_the_answer_begun_early_is_the_one_given_and_asked_for_once(settings, apis):
    claude = StreamingClaude()
    brain, conv = make_brain(settings, apis, claude), Conversation()
    claude.script = [sse(["Because of how ", "light scatters."])]

    async def go():
        head = await brain.head_start("Why is the sky blue?", conv, {})
        assert head is not None
        await asyncio.sleep(0.05)
        return await brain.handle("Why is the sky blue?", conv, {"head": head})
    r = run(go())
    assert r.text == "Because of how light scatters." and len(claude.requests) == 1


def test_a_head_start_on_the_wrong_words_is_thrown_away(settings, apis):
    claude = StreamingClaude()
    brain, conv = make_brain(settings, apis, claude), Conversation()
    claude.script = [sse(["Blue."]), claude_message(claude_text("Red."))]

    async def go():
        head = await brain.head_start("Why is the sky blue?", conv, {})
        await asyncio.sleep(0.05)
        return await brain.handle("Why is the sky red at night?", conv, {"head": head})
    assert run(go()).text == "Red." and asked(claude.requests[-1]).startswith("Why is the sky red")


def test_commands_never_get_a_head_start(settings, apis, claude):
    brain = make_brain(settings, apis, claude)
    for line in ("set a timer for 5 minutes", "stop", "what time is it", "good night"):
        assert run(brain.head_start(line, Conversation(), {})) is None, line
    assert not claude.requests


# ---------- the quiet listen after an answer ----------
def test_the_check_and_the_answer_happen_together(settings):
    """It used to ask "was that for me?", wait 1 to 1.7 s for that, and only then start on the answer."""
    from tests.test_listen_fixes import setup, voice
    hub, s, ws, spoken = setup(settings, "what about neutron stars")
    voice(hub, "Alex")
    began = {}

    async def addressed(*a, **kw):
        began.setdefault("check", time.monotonic())
        await asyncio.sleep(0.2)
        began["checked"] = time.monotonic()
        return True

    async def handle(text, conv, ctx=None, **kw):
        from buddy.brain import Reply
        began["answer"] = time.monotonic()
        return Reply("They're tiny.", intent="llm")
    hub.judge.addressed, hub.brain.handle = addressed, handle
    run(hub.process_audio(s, np.zeros(16000, np.int16), 1.0, silent="soft"))
    assert began["answer"] < began["checked"] and spoken[0].endswith("They're tiny.")


def test_words_for_someone_else_get_no_light_and_no_sound(settings):
    from tests.test_listen_fixes import setup, voice
    hub, s, ws, spoken = setup(settings, "what about you, are you coming tonight")
    voice(hub, "Alex")

    async def addressed(*a, **kw):
        await asyncio.sleep(0.05)
        return False

    async def handle(text, conv, ctx=None, **kw):
        from buddy.brain import Reply
        return Reply("I'd love to.", intent="llm")
    hub.judge.addressed, hub.brain.handle = addressed, handle
    s.state = "thinking"
    run(hub.process_audio(s, np.zeros(16000, np.int16), 1.0, silent="soft"))
    states = [m.get("state") for m in ws.sent if isinstance(m, dict) and m.get("type") == "state"]
    assert spoken == [] and "thinking" not in states and s.state == "idle"


def test_closing_a_song_while_its_being_read_doesnt_crash():
    """22 Dec 2026: the reader thread was mid-read when the song was closed, and the whole of Buddy went down with it."""
    import threading
    from buddy.music import Decoder
    d = Decoder.__new__(Decoder)
    d._using, d._closed = threading.Lock(), False
    events, reading, go_on = [], threading.Event(), threading.Event()

    class File:
        def close(self):
            events.append("closed")

    def slow_read():
        reading.set()
        go_on.wait(2)
        events.append("read")
        return b"xx"
    d.file, d._read = File(), slow_read
    t = threading.Thread(target=d.read)
    t.start()
    reading.wait(2)
    d.close()  # straight back, without waiting and without closing under the reader
    assert events == []
    go_on.set()
    t.join(2)
    for _ in range(100):
        if len(events) == 2:
            break
        time.sleep(0.01)
    assert events == ["read", "closed"] and d.read() == b""


# ---------- the whole way through: pause, head start, final words, one answer ----------
def whole_way(settings, early_words, final_words, silent=None):
    from tests.test_streaming import streamed_hub
    from tests.fakes import FakeSTT
    c = StreamingClaude()
    hub, s, board, apis = streamed_hub(settings, c)
    hub.voiceid_knows_someone = lambda: False
    c.script = [sse(["It scatters ", "blue light most."]), sse(["A different answer."])]
    apis.transcripts = [final_words]
    s.silent, s.follow_up, s.begun_n = silent, "", 0

    async def go():
        done = asyncio.get_running_loop().create_future()
        done.set_result(early_words)
        s.early = {"task": done, "speech_chunks": 1, "audio": np.zeros(16000, np.int16), "thought": False}
        s.endpointer = SimpleNamespace(speech_chunks=1, silent_run=4, chunk_s=0.032)  # an eighth of a second of quiet
        s._think_early(s.early)
        for _ in range(400):  # until Claude has been asked, before the final words are in
            await asyncio.sleep(0.01)
            if c.requests:
                break
        assert c.requests, "the head start never asked"
        s.early = None
        await hub.process_audio(s, np.zeros(32000, np.int16), 1.5, silent=silent)
        await asyncio.sleep(0.05)
    run(go())
    return hub, c


def test_the_same_words_get_the_answer_that_was_begun(settings):
    hub, c = whole_way(settings, "Tell me about the colour of the sky.", "Tell me about the colour of the sky.")
    assert len(c.requests) == 1 and hub.conv.last_reply == "It scatters blue light most."


def test_more_words_get_a_fresh_answer_and_the_early_one_is_never_heard(settings):
    hub, c = whole_way(settings, "Tell me about the colour of the sky.", "Tell me about the colour of the sky on Mars at sunset.")
    assert asked(c.requests[-1]).startswith("Tell me about the colour of the sky on Mars")
    assert hub.conv.last_reply == "A different answer." and len([m for m in hub.conv.history if m["role"] == "user"]) == 1
