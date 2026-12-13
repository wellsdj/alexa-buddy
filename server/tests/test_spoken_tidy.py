"""No private notes out loud, days said as days, and its own voice doesn't stop it."""
from datetime import date

import pytest

from buddy.brain import speakable
from buddy.dates import NoNotes, spoken_dates

SUNDAY = date(2026, 12, 13)


@pytest.mark.parametrize("written, said", [
    ("Maths is due Tuesday 15 Dec, offline.", "Maths is due Tuesday, offline."),
    ("Due Mon 14 Dec.", "Due Monday."),
    ("That's due 16 Dec.", "That's due Wednesday."),
    ("It's on 14 December.", "It's tomorrow."),
    ("Your mock is on Monday 18 January.", "Your mock is on Monday 18 January."),
    ("The trip is 3 Feb.", "The trip is 3 February."),
    ("See you on Sat.", "See you on Saturday."),
    ("The sun sat on the wed cake.", "The sun sat on the wed cake."),
])
def test_dates_as_people_say_them(written, said):
    assert spoken_dates(written, SUNDAY) == said


@pytest.mark.parametrize("size", [1, 3, 7, 400])
def test_a_note_never_gets_out_however_it_arrives(size):
    text = 'Before. [[note, not spoken: they said "off" and then [x] happened]]\nAfter, a [bracket] is fine.'
    n = NoNotes()
    out = "".join(n.feed(text[i:i + size]) for i in range(0, len(text), size)) + n.rest()
    assert out == "Before. After, a [bracket] is fine."
    assert speakable(text) == "Before. After, a [bracket] is fine."


def test_an_unfinished_note_is_dropped():
    n = NoNotes()
    assert n.feed("Hello. [[note, not sp") + n.feed("oken: secret") + n.rest() == "Hello. "


def test_hearing_only_itself_after_a_cut_off_carries_on(settings):
    import asyncio

    import numpy as np

    from tests.test_floor import scene
    hub, s, board = scene(settings)
    spoken, passed = [], []

    async def speak(text, *a, **k):
        spoken.append(text)

    async def accept(*a, **k):
        passed.append(a)

    async def words(audio, prompt, speech_s):
        return "going quiet for the evening then"
    s.speak, hub._accept, hub.stt.transcribe = speak, accept, words
    s.cut_in, s.interrupted_at = True, __import__("time").time()
    s.interrupted_text = "Right, I am going quiet for the evening then."
    hub.conv.interrupted = "Sleep well."
    asyncio.run(hub.process_audio(s, np.zeros(16000, np.int16), 1.0))
    assert spoken == ["Sleep well."] and not passed
