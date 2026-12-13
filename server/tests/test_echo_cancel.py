"""Echo cancelling: the board is told whether to take Buddy's own voice out of the mic."""
import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest

from buddy.hub import Hub, Session
from tests.test_alarm_pause import FakeWS


def test_board_is_told_on_connect_and_when_changed(settings):
    hub = Hub(settings)
    ws = FakeWS()
    s = Session(hub, ws, "device", "esp32")
    hub.sessions = {s.id: s}
    asyncio.run(hub.greet(s))
    assert {"type": "aec", "on": True} in ws.sent

    async def change():
        settings.update({"echo_cancel": False})
        await asyncio.sleep(0.05)
    asyncio.run(change())
    assert ws.sent[-1] == {"type": "aec", "on": False} or {"type": "aec", "on": False} in ws.sent


def test_the_startup_sound_plays_once_per_switch_on(settings):
    from buddy.hub import Hub, Session
    from tests.test_alarm_pause import FakeWS
    hub = Hub(settings)
    played = []
    for i in range(5):  # reconnecting over and over while starting up
        s = Session(hub, FakeWS(), "device", "esp32")
        s.info = {"uptime": 3 + i}
        async def snd(s=s):
            played.append(1)
        s.play_startup_sound = snd
        asyncio.run(hub.greet(s))
        import time as _t
        _t.sleep(1)
    assert len(played) == 1


# The canceller itself (firmware/buddy/aec.h), run on this computer against a pretend room (aec_sim.cpp).
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def sim(tmp_path_factory):
    cxx = shutil.which("clang++") or shutil.which("g++")
    if not cxx:
        pytest.skip("no C++ compiler")
    exe = tmp_path_factory.mktemp("aec") / "aec_sim"
    subprocess.run([cxx, "-std=c++17", "-O2", "-I", str(ROOT / "firmware" / "buddy"), "-o", str(exe),
                    str(ROOT / "server" / "tests" / "aec_sim.cpp")], check=True)

    def run(skipped, hand_over):
        out = subprocess.run([str(exe), str(skipped), str(hand_over)], check=True, capture_output=True, text=True).stdout
        w = out.split()
        return int(w[1]), float(w[3]), int(w[5])
    return run


@pytest.mark.parametrize("skipped,hand_over", [(0, 1), (100, 1), (100, 0)])
def test_the_echo_is_found_even_after_blocks_are_skipped(sim, skipped, hand_over):
    """2 s of skipped blocks used to leave it at "lag -1, 0 dB" for good."""
    lag, removed_db, resyncs = sim(skipped, hand_over)
    assert 900 < lag < 1050 and removed_db > 10
    assert resyncs == (1 if skipped and not hand_over else 0)


def test_the_board_hands_over_every_block():
    src = (ROOT / "firmware" / "buddy" / "buddy_main.cpp").read_text()
    assert "aec.processMic(out, frames, cancel);" in src


def test_the_board_reports_the_echo_in_every_report():
    """Sent only on connecting, the figures always read as they had at switch-on."""
    src = (ROOT / "firmware" / "buddy" / "buddy_main.cpp").read_text()
    health = src[src.index("static void addHealth("):]
    health = health[:health.index("\n}")]
    for key in ("aec_ready", "aec_lag", "aec_db", "aec_match", "aec_played", "aec_checks", "aec_noroom"):
        assert f'doc["{key}"]' in health
