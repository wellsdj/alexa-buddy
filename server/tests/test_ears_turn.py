"""The doubted words travel from the ears to the brain, and only for the line they belong to."""
import inspect

from buddy import hub, stt


def test_the_doubts_survive_the_tidy_up():
    h = stt.Heard("Play some show music.", 0.9, ("show",))
    out = stt.clean_transcript(h, 1.5)
    assert out.unsure == ("show",) and out.confidence == 0.9


def test_the_head_start_and_the_real_turn_are_told_the_same():
    """Told differently, the early answer is thrown away and every doubted line starts again (slower and paid for twice)."""
    src = inspect.getsource(hub)
    assert '{**self._turn_ctx(s, {}), "unsure": unsure}' in src and '"unsure": s.heard_unsure}' in src
    assert "s.heard_unsure = ()" in src


def test_a_recording_is_found_when_the_ears_spell_it_differently_but_never_for_another_number():
    from bench.cassette import nearest
    t = [{"model": "m", "said": "|hey buddy what s fifteen per cent of sixty", "n": 1}, {"model": "m", "said": "|set a timer for fifty minutes please", "n": 2}]
    assert nearest(t, "m", "|hey buddy what s 15 percent of 60")["n"] == 1
    assert nearest(t, "m", "|set a timer for 15 minutes please") is None
    assert nearest(t, "other", "|set a timer for 50 minutes please") is None and nearest(t, "m", "|who won the grand prix") is None
