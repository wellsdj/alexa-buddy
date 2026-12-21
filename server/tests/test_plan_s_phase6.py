"""Plan S phase 6: the desk unit's early warnings, and the firmware rules that keep loop() from stalling."""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

import numpy as np

from buddy import board_limits

FW = Path(__file__).resolve().parents[2] / "firmware"


def run(c):
    return asyncio.run(c)


def board(settings, monkeypatch):
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    s.role = "device"
    said = []

    async def announce(sess, text, **how):
        said.append(text)
        return True
    hub.announce = announce
    hub.awake = True
    monkeypatch.setattr(s, "evening_quiet", lambda: False)
    monkeypatch.setattr(hub, "devices", lambda: [s])
    return hub, s, said


def test_a_crash_is_said_but_a_normal_start_is_not(settings, monkeypatch):
    hub, s, said = board(settings, monkeypatch)
    for normal in ("power on", "restart", "wake", ""):
        run(hub.board_started(s, normal))
    assert said == []
    run(hub.board_started(s, "brownout"))
    assert len(said) == 1 and "power" in said[0]
    run(hub.board_started(s, "crash"))  # the same kind of warning isn't repeated for hours
    assert len(said) == 1


def test_a_warning_at_night_waits_for_the_morning(settings, monkeypatch):
    hub, s, said = board(settings, monkeypatch)
    monkeypatch.setattr(s, "evening_quiet", lambda: True)
    run(hub.board_started(s, "watchdog"))
    assert said == [] and "stuck" in hub.selfcheck.pending()


def test_no_sound_reaching_the_radio_is_noticed_after_two_silent_replies(settings, monkeypatch):
    hub, s, said = board(settings, monkeypatch)
    s.sent_peak = 9000
    run(hub.sound_reached_the_radio(s, {"peak": 0}))
    assert not hub.selfcheck.pending()
    run(hub.sound_reached_the_radio(s, {"peak": 0}))
    assert said == [] and "never reached the radio" in hub.selfcheck.pending()  # (it can't be said through the radio)


def test_a_reply_that_played_resets_the_count_and_silent_sends_are_not_blamed(settings, monkeypatch):
    hub, s, said = board(settings, monkeypatch)
    s.sent_peak = 9000
    run(hub.sound_reached_the_radio(s, {"peak": 0}))
    run(hub.sound_reached_the_radio(s, {"peak": 7000}))
    run(hub.sound_reached_the_radio(s, {"peak": 0}))
    assert s.silent_replies == 1
    s.sent_peak = 0  # the Mac sent nothing audible: the board was right to play nothing
    run(hub.sound_reached_the_radio(s, {"peak": 0}))
    run(hub.sound_reached_the_radio(s, {"peak": 0}))
    assert not hub.selfcheck.pending()
    run(hub.sound_reached_the_radio(s, {}))  # an older board that doesn't report it: ignored


def test_sent_sound_is_measured_per_reply(settings):
    from tests.test_quiet_wake import setup
    hub, s, ws, spoken = setup(settings, "")
    run(s.send_json({"type": "audio_start", "seq": 3, "rate": 16000}))
    run(s.send_audio(3, (np.ones(800, "<i2") * 5000).tobytes()))
    assert s.sent_peak == 5000
    run(s.send_json({"type": "audio_start", "seq": 4, "rate": 16000}))
    assert s.sent_peak == 0


def test_a_dead_mic_is_warned_once(settings, monkeypatch):
    hub, s, said = board(settings, monkeypatch)
    s.mic_seen_at, s.mic_live_at = time.time(), time.time() - 1200
    monkeypatch.setattr(hub, "sessions", {"a": s})
    run(hub.check_mic_alive())
    run(hub.check_mic_alive())
    assert len(said) == 1 and "silence" in said[0]


def test_a_stall_names_the_part_that_caused_it():
    w = board_limits.check({"loop_max_ms": 1500, "loop_part": "socket", "loop_part_ms": 1400})
    assert any("mostly in its socket step" in x["what"] if isinstance(x, dict) else "mostly in its socket step" in str(x) for x in w)


# ---------- firmware rules (read from the source) ----------
def src():
    return (FW / "buddy" / "buddy_main.cpp").read_text()


def test_every_part_of_loop_is_timed_and_the_slowest_is_reported():
    c = src()
    loop = c[c.index("void loop() {"):]
    for part in ("readUsb", "pumpSocket", "pumpMic", "handleButton", "checkAlarms", "maintainConnection", "wifiTasks", "sendStats"):
        assert re.search(r"lap\(LP_\w+\);\s*" + part + r"\(\);", loop), part
    assert '"loop_part"' in c and "memset(partMaxMs" in c


def test_the_board_says_why_it_started_and_what_really_played():
    c = src()
    assert 'doc["reset"]' in c and "esp_reset_reason()" in c
    assert 'doc["peak"] = (int)replyPeak' in c


def test_the_libraries_long_waits_are_capped_in_the_build():
    sh = (FW / "build.sh").read_text()
    assert re.search(r"-DWEBSOCKETS_TCP_TIMEOUT=(\d+)", sh) and int(re.search(r"WEBSOCKETS_TCP_TIMEOUT=(\d+)", sh).group(1)) <= 2000


def test_the_mic_has_two_seconds_of_room():
    plan = (FW / "buddy" / "memory_plan.h").read_text()
    assert re.search(r"X\(MIC,\s+BIG,\s+64 \* 1024", plan)
