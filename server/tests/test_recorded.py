"""Homework and the day's lessons are recorded once, then replayed: no Claude, no voice credits."""
import asyncio

import pytest

from buddy import homework
from buddy.tts import TTSRouter

LONG = "Here's your homework, soonest first. " + "Maths: page twelve, due Tuesday. " * 6


class Voice:
    available, calls, last_error, quota = True, 0, "", None

    async def stream(self, text):
        self.calls += 1
        yield b"\x01\x00" * 4000


def said(router, text):
    async def run():
        return b"".join([c async for c in router.stream(text)])
    return asyncio.run(run())


def test_recorded_once_then_free_even_after_a_restart_and_with_no_credits(settings):
    voice = Voice()
    router = TTSRouter(settings, eleven=voice, piper=Voice())
    router.record_once(LONG)
    first = said(router, LONG)
    voice.available = False  # out of credits
    again = TTSRouter(settings, eleven=voice, piper=Voice())  # restarted: the file is what counts
    assert said(again, LONG) == first and voice.calls == 1 and again.last_engine == "elevenlabs (recorded)"


def test_other_long_answers_are_not_kept(settings):
    voice = Voice()
    router = TTSRouter(settings, eleven=voice, piper=Voice())
    said(router, LONG)
    router.recent.clear()  # (a repeat straight away is replayed for a few minutes: see test_credit_saving)
    said(router, LONG)
    assert voice.calls == 2


@pytest.mark.parametrize("line, plain", [
    ("What's my homework?", True), ("Um, can you tell me my homework please?", True),
    ("Hey buddy, have I got any homework tonight?", True), ("What homework do I have?", True),
    ("What's my maths homework?", False), ("Check my homework again on Bromcom", False),
    ("How do I do my homework?", False), ("Remind me to do my homework", False),
])
def test_only_the_plain_question_skips_claude(line, plain):
    assert homework.plain_ask(line) is plain


def test_the_rundown_drops_the_past_and_the_remarks():
    from datetime import date
    text = ("Here's what's coming up, soonest first. Art: sketch, due Monday 14 Dec. Maths: sheet, due Wednesday "
            "16 Dec. I couldn't see anything past that.")
    assert homework.rundown(text, date(2026, 12, 15)) == ("Here's your homework, soonest first. "
                                                          "Maths: sheet, due Wednesday 16 Dec.")
