"""23 Dec 2026: "I want it to get exactly what I want, with that goal in mind", and "if I say hey buddy again it should say hang on one sec"."""
import asyncio
import time
from types import SimpleNamespace

import numpy as np
import pytest

from buddy import goal
from buddy.brain import Conversation
from tests.fakes import claude_message, claude_text
from tests.test_llm_brain import make_brain
from tests.test_streaming import StreamingClaude, streamed_hub


@pytest.mark.parametrize("said", ["you said that already", "I told you, not in Leeds", "no, can you find one that's closer to the station",
                                  "that's not what I wanted", "just stick to the ideas I gave you", "give me five more you haven't said yet",
                                  "I don't want the one in York", "what I meant was a museum", "I wanted you to keep it simple"])
def test_pushing_back_is_noticed(said):
    assert goal.pushes_back(said)


@pytest.mark.parametrize("said", ["no thanks", "no, it's fine thank you", "no", "tell me a joke", "what's the capital of Peru", "no worries, thanks for all that",
                                  "I want a sandwich", "play some jazz", "what did you say", "no need to do that one now"])
def test_ordinary_lines_arent(said):
    assert not goal.pushes_back(said)


def chat(brain, claude, *lines):
    conv = Conversation()
    for line in lines:
        claude.script.append(claude_message(claude_text("How about the stadium tour?")))
        asyncio.run(brain.handle(line, conv, {"speaker": "wells"}))
    return claude.requests


def test_after_a_push_back_the_better_model_gets_everything_he_asked_for(settings, apis, claude):
    sent = chat(make_brain(settings, apis, claude), claude, "give me ideas for Saturday with my uncle, we like the tank museum",
                "somewhere gentle because he has a bad knee", "no, I told you we like the tank museum, no stadium tours", "okay and one more idea")
    assert [r["model"] for r in sent] == ["claude-haiku-5-5"] * 2 + ["claude-sonnet-5-5"] * 2
    assert "had to correct you" not in str(sent[1])
    for r in sent[2:]:
        assert "- give me ideas for Saturday with my uncle, we like the tank museum\n- somewhere gentle" in str(r).replace("\\\\n", "\n").replace("\\n", "\n")
        assert "had to correct you" in str(r)


def test_one_small_correction_stays_quick(settings, apis, claude):
    sent = chat(make_brain(settings, apis, claude), claude, "tell me how far away the moon is", "no, just give me the number")
    assert [r["model"] for r in sent] == ["claude-haiku-5-5"] * 2


def test_it_ends_with_the_chat(settings):
    conv = Conversation()
    conv.add("user", "find me a cafe in Leeds")
    conv.add("assistant", "Try Blue.")
    assert goal.live(conv, "no, I don't want that one")
    for m in conv.history:
        m["t"] = time.time() - goal.SAME_CHAT_S - 60
    assert not goal.live(conv, "no, I don't want that one") and goal.context(conv, "tell me a joke") == ""


def test_the_same_line_asks_claude_the_same_thing_twice(settings):
    conv = Conversation()
    conv.add("user", "find me a cafe in Leeds")
    conv.add("assistant", "Try Blue.")
    assert goal.context(conv, "I told you, a quiet one") == goal.context(conv, "I told you, a quiet one") != ""  # (the head start)


WAKE = SimpleNamespace(confident=True, score=0.95)


def working(settings, state, words="hey buddy", **now):
    """A turn that is still being worked out, and "hey buddy" said again."""
    hub, s, board, apis = streamed_hub(settings, StreamingClaude())
    said, stopped = [], []

    async def interim(text):
        said.append(text)
    s.interim = interim

    async def heard(*a, **k):
        return words
    hub.stt.transcribe = heard

    async def go():
        s.reply_task = work = asyncio.create_task(asyncio.sleep(5))
        s.turn_running = 1
        s.state = state
        s.thinking_at = time.monotonic() - now.get("thinking", 3)
        s.sound_ends = time.monotonic() - now.get("silent", 2)
        s.live_stream = object()
        s.vad_history.extend([0.0] * 80)
        await s._on_audio(np.zeros(512, np.int16), WAKE, [0.0])
        first = s.state
        await s._on_audio(np.zeros(512, np.int16), WAKE, [0.0])  # (and again at once: said once)
        await asyncio.sleep(1.8)
        stopped.append(work.cancelled())
        work.cancel()
        return first
    return asyncio.run(go()), said, stopped[0]


@pytest.mark.parametrize("state", ["thinking", "speaking"])
def test_called_again_while_working_it_says_hang_on_and_keeps_going(settings, state):
    first, said, stopped = working(settings, state)
    assert said == ["Hang on, one sec."] and first == state and not stopped


def test_never_mind_still_stops_it(settings):
    _, said, stopped = working(settings, "thinking", "hey buddy never mind")
    assert said == ["Hang on, one sec."] and stopped


def test_its_own_hang_on_doesnt_stop_it(settings):
    assert not working(settings, "thinking", "hey buddy hang on one sec")[2]


def test_cutting_in_while_it_talks_still_works(settings):
    first, said, stopped = working(settings, "speaking", silent=-1)  # there is still sound to come
    assert said == [] and first == "listening" and stopped


def test_an_answer_thats_about_to_come_isnt_held_up(settings):
    assert working(settings, "thinking", thinking=0.2)[1] == []
