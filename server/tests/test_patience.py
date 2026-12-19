"""Patient listening: the longer someone has been talking, the longer Buddy waits before deciding they've finished."""
import asyncio
import json

import pytest

from buddy.config import Settings
from buddy.vad import CHUNK, Endpointer
from tests.test_quiet_wake import setup

CHUNK_S = CHUNK / 16000


def make(**kw):
    base = dict(silence_ms=600, no_speech_s=6.0, max_s=120.0, patience_start_s=10, patience_ramp_s=30,
                patience_cap_ms=2000)
    base.update(kw)
    return Endpointer(**base)


def speak(ep, seconds):
    return ep.update([0.9] * round(seconds / CHUNK_S))


def pause(ep, seconds):
    return ep.update([0.0] * round(seconds / CHUNK_S))


def test_a_short_command_still_ends_after_600_ms():
    ep = make()
    assert speak(ep, 2.0) is None
    assert pause(ep, 0.5) is None and pause(ep, 0.2) == "end"


def test_without_patience_it_behaves_as_before():
    ep = make(patience_start_s=0)
    speak(ep, 40.0)
    assert ep.pause_needed_ms() == 600 and pause(ep, 0.7) == "end"


@pytest.mark.parametrize("talked, pause_s, ends", [
    (12, 0.60, False),   # 12 s in, the wait is about 0.69 s: a 0.6 s breath doesn't end it...
    (12, 0.80, True),    # ...but a clear pause does
    (25, 1.20, False),   # 25 s in the wait is 1.3 s
    (25, 1.45, True),
    (60, 1.90, False),   # long since at the cap of 2 s
    (60, 2.10, True),
])
def test_the_wait_grows_with_how_long_they_have_talked(talked, pause_s, ends):
    ep = make()
    speak(ep, talked)
    assert (pause(ep, pause_s) == "end") is ends


def test_the_wait_never_goes_above_the_cap():
    ep = make()
    speak(ep, 100.0)
    assert ep.pause_needed_ms() == 2000
    speak(ep, 10.0)
    assert ep.pause_needed_ms() == 2000


def test_the_wait_grows_in_a_straight_line():
    ep = make()
    speak(ep, 10.0)
    assert ep.pause_needed_ms() == 600
    speak(ep, 15.0)
    assert abs(ep.pause_needed_ms() - 1300) < 40  # halfway through the 30 s ramp
    speak(ep, 15.0)
    assert ep.pause_needed_ms() == 2000


def test_the_safety_stop_is_far_beyond_the_old_15_seconds():
    ep = make(max_s=120.0)
    assert speak(ep, 60.0) is None  # the old 15 s limit would have cut this off
    assert speak(ep, 61.0) == "max"


def test_a_cap_lower_than_the_normal_pause_changes_nothing():
    ep = make(patience_cap_ms=300)
    speak(ep, 30.0)
    assert ep.pause_needed_ms() == 600


def test_real_listening_is_patient_but_silent_room_checks_are_not(settings):
    hub, s, ws, spoken = setup(settings, "")
    asyncio.run(s.start_listening(earcon=False))
    assert s.endpointer.patience_start_s == 10 and s.endpointer.patience_cap_ms == 2000
    asyncio.run(s.start_listening(silent="room", earcon=False))
    assert s.endpointer.patience_start_s == 0  # strict: so the TV doesn't keep a room check going


def test_the_old_15_second_cut_becomes_a_120_second_safety_stop(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"settings_version": 4, "max_listen_s": 15}))
    assert Settings(tmp_path)["max_listen_s"] == 120
    (tmp_path / "settings.json").write_text(json.dumps({"settings_version": 4, "max_listen_s": 45}))
    assert Settings(tmp_path)["max_listen_s"] == 45  # a value they chose themselves is kept


def test_the_numbers_can_be_tuned_by_voice_and_stays_inside_safe_ranges(settings):
    from buddy import tuning
    assert tuning.change(settings, "patience_cap_ms", 3000)[0] and settings["patience_cap_ms"] == 3000
    tuning.change(settings, "patience_cap_ms", 99999)  # too big: held at the top of its safe range
    assert settings["patience_cap_ms"] == 4000
    assert tuning.change(settings, "patience_start_s", 0)[0] and settings["patience_start_s"] == 0
