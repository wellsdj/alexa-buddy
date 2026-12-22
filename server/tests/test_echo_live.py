"""22 Dec 2026: with Spotify on, he had to shout. The music is taken out of the mic as it comes in, by a filter that keeps learning."""
import numpy as np
import pytest

from buddy.echo import SR, EchoReference
from buddy.echo_live import LiveCleaner

STEP = 1920


def scene(seconds=14, lag=0.9, seed=1, slip_at=None):
    rng = np.random.default_rng(seed)
    n = int(seconds * SR)
    m = np.convolve(rng.standard_normal(n), np.ones(6) / 6, "same")
    m *= .08 * (1 + .6 * np.sin(np.arange(n) / 5000)) / np.std(m)
    k = np.arange(2400)
    room = rng.standard_normal(2400) * np.exp(-k / 500) * .15
    room[0] = 1
    z = 1 << int(np.ceil(np.log2(n + 2400)))
    echo = np.fft.irfft(np.fft.rfft(m, z) * np.fft.rfft(room, z), z)[:n]
    mic = np.concatenate([np.zeros(int(lag * SR)), echo])[:n] * .6 + rng.standard_normal(n) * .0004
    if slip_at:
        a = int(slip_at * SR)
        mic = np.concatenate([mic[:a], mic[a + 800:], np.zeros(800)])
    return m, mic


def play(m, mic, jitter=0.0, piece=STEP, wrap=None):
    ref = EchoReference(clock=lambda: 0)
    live, out, rng, sent = LiveCleaner(ref), [], np.random.default_rng(2), 0
    x = np.clip(mic * 32768, -32768, 32767).astype(np.int16)
    for k in range(0, len(x) - piece + 1, piece):
        now = 100 + (k + piece) / SR
        ref.add((m[sent:k + piece] * 32767).astype("<i2").tobytes(), SR, now=now - piece / SR)
        sent = k + piece
        out.append(live.feed(x[k:k + piece], now + rng.uniform(0, jitter)))
    return live, x, np.concatenate(out)


def quieter(x, y, a, b):
    s = slice(int(a * SR), int(b * SR))
    return 20 * np.log10(np.std(x[s].astype(float)) / np.std(y[s].astype(float)))


def test_the_music_goes_and_stays_gone():
    live, x, y = play(*scene())
    assert len(y) == len(x) // STEP * STEP and quieter(x, y, 8, 13) > 15 and live.lag is not None


def test_late_and_early_deliveries_change_nothing():
    _, x, y = play(*scene(), jitter=0.1)
    assert quieter(x, y, 8, 13) > 15


def test_it_finds_its_place_again_after_a_hiccup():
    _, x, y = play(*scene(slip_at=7))
    assert quieter(x, y, 10, 13) > 12


def test_a_voice_over_the_music_comes_through_and_is_not_learned_away():
    m, mic = scene()
    t = np.arange(SR) / SR
    voice = .05 * np.sin(2 * np.pi * 300 * t) * (np.sin(2 * np.pi * 4 * t) > 0)
    mic[9 * SR:10 * SR] += voice
    _, x, y = play(m, mic)
    got = y[9 * SR:10 * SR] / 32768
    assert np.corrcoef(got, voice)[0, 1] > .9 and quieter(x, y, 11, 13) > 12


@pytest.mark.parametrize("piece", [1920, 1000, 320])
def test_the_length_is_always_the_same(piece):
    _, x, y = play(*scene(4), piece=piece)
    assert len(y) == len(x) // piece * piece


def test_with_nothing_playing_the_mic_is_untouched():
    ref = EchoReference(clock=lambda: 0)
    live = LiveCleaner(ref)
    p = np.random.default_rng(3).integers(-900, 900, STEP).astype(np.int16)
    assert all(np.array_equal(live.feed(p, 50 + i * .12), p) for i in range(12)) and live.matching(p) is None


def test_music_that_never_reaches_the_mic_changes_nothing():
    m, _ = scene(6)
    mic = np.random.default_rng(9).standard_normal(len(m)) * .01
    _, x, y = play(m, mic)
    assert np.array_equal(x[:len(y)], y)


def test_a_recording_is_only_swapped_for_its_own_clean_copy():
    live, x, y = play(*scene())
    end = len(y)
    assert np.array_equal(live.matching(x[end - 30000:end]), y[-30000:])
    assert live.matching(x[end - 30100:end - 100]) is None and live.matching(np.zeros(60 * SR, np.int16)) is None
