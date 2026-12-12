"""Buddy's volume goes 0-30.

1-10 is the desk unit's own volume (10 = it passes the sound on untouched). Buddy's voice is kept well under the most
the sound chip can send, so there's room above that: 11-30 make the sound itself louder here on the Mac, just before
it's sent, so the board needs no new software. A limiter holds the loudest moments just under full, so it gets denser
rather than crackling.

Why go that high: the louder Buddy's signal in the cable, the lower the radio's volume can be, and the radio's own
hiss goes down with it. Over SAFE_MAX is the danger zone: Buddy asks first, as it's very loud if the radio is up.
"""
from __future__ import annotations

import numpy as np

BOARD_MAX = 10
SAFE_MAX = 20
MAX = 30
DB_A_STEP = 0.9  # each step over 10: 30 is 18 dB up, about as much as a voice can take

FRAME = 160
CEILING = 32768 * 10 ** (-1 / 20)
KNEE = 32768 * 10 ** (-4 / 20)
OVERDRIVE = 10 ** (2 / 20)  # this far over full is left to the smooth rounding-off
RECOVER = 10 ** (0.25 / 20)  # how fast it comes back up after a loud moment, per frame


def clamp(level) -> int:
    return max(0, min(MAX, int(level)))


def dangerous(new: int, old: int) -> bool:
    """Going up, into or further into the danger zone."""
    return new > SAFE_MAX and new > old


def boost(volume: int) -> float:
    return 10 ** (DB_A_STEP * max(0, clamp(volume) - BOARD_MAX) / 20)


class Booster:
    """Makes a stream of 16-bit sound louder without letting it crackle."""

    def __init__(self):
        self.gain = 1.0

    def process(self, pcm: bytes, volume: int) -> bytes:
        want = boost(volume)
        if want <= 1.0:
            self.gain = 1.0
            return pcm
        x = np.frombuffer(pcm[:len(pcm) - len(pcm) % 2], dtype="<i2").astype(np.float64)
        if not len(x):
            return pcm
        n = -(-len(x) // FRAME)
        peaks = np.abs(np.pad(x, (0, n * FRAME - len(x)))).reshape(n, FRAME).max(axis=1)
        most = np.minimum(want, CEILING * OVERDRIVE / np.maximum(peaks, 1.0))
        gains = np.empty(n + 1)
        gains[0] = min(self.gain, want) if self.gain > 1.0 else most[0]
        for i in range(n):  # down at once for a loud moment, back up gently
            gains[i + 1] = min(most[i], gains[i] * RECOVER)
        gains[:-1] = np.minimum(gains[:-1], gains[1:])  # already down when the loud moment starts
        self.gain = float(gains[-1])
        ramp = np.interp(np.arange(len(x)), np.arange(n + 1) * FRAME, gains)
        y = x * ramp
        over = np.abs(y) > KNEE
        if over.any():
            room = CEILING - KNEE
            y[over] = np.sign(y[over]) * (KNEE + room * np.tanh((np.abs(y[over]) - KNEE) / room))
        return y.astype("<i2").tobytes()
