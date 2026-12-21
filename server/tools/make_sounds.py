"""Makes Buddy's sound language (Plan S, phase 4a) with numpy: nothing downloaded, nothing recorded.

    python tools/make_sounds.py            # writes sounds/sets/<set>/<cue>.pcm (16 kHz mono 16-bit, like the other sounds)

Five cues, each always meaning the same thing:
    listening  the turn-on sound you already have (not remade here)
    got_it     a soft tick: "heard you, doing it" (instead of words, for commands like lights, volume and stop)
    thinking   a quiet hum while Claude works; it stops the moment speech starts
    done       a rising two-note: finished
    error      a falling two-note: that didn't work
Three sets to choose between (the /sounds page plays them): "glass" (soft and bell-like), "ship" (a bit sci-fi: a clean
sweep and a low pulse) and "calm" (warm and low). Levels are kept gentle so they sit under Buddy's voice.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

SR = 16000
CUES = ("got_it", "thinking", "done", "error")
SETS = ("glass", "ship", "calm")
PEAK_DB = {"got_it": -14.0, "thinking": -26.0, "done": -12.0, "error": -12.0}  # peak level of each cue (dB full scale)


def t_of(seconds: float) -> np.ndarray:
    return np.arange(int(seconds * SR)) / SR


def env(n: int, attack: float, release: float) -> np.ndarray:
    """A soft start and a soft end, so nothing clicks."""
    a, r = max(1, int(attack * SR)), max(1, int(release * SR))
    e = np.ones(n)
    e[:a] = np.linspace(0, 1, a) ** 1.5 if a < n else e[:a]
    e[-r:] = np.minimum(e[-r:], np.linspace(1, 0, min(r, n)) ** 2)
    return e


def bell(freq: float, seconds: float, decay: float = 7.0, partials=(1.0, 2.01, 3.02), amps=(1.0, 0.35, 0.12)) -> np.ndarray:
    t = t_of(seconds)
    x = sum(a * np.sin(2 * np.pi * freq * p * t) for p, a in zip(partials, amps))
    return x * np.exp(-decay * t) * env(len(t), 0.004, 0.02)


def sweep(f0: float, f1: float, seconds: float, shape: float = 1.0) -> np.ndarray:
    t = t_of(seconds)
    f = f0 + (f1 - f0) * (t / seconds) ** shape
    phase = 2 * np.pi * np.cumsum(f) / SR
    return np.sin(phase) * env(len(t), 0.01, 0.06)


def tone(freq: float, seconds: float, detune: float = 0.0, warmth: float = 0.0) -> np.ndarray:
    t = t_of(seconds)
    x = np.sin(2 * np.pi * freq * t) + (np.sin(2 * np.pi * (freq + detune) * t) if detune else 0)
    x = x + warmth * np.sin(2 * np.pi * freq * 2 * t)
    return x * env(len(t), 0.015, 0.08)


def hum(freq: float, seconds: float, pulse_hz: float, depth: float) -> np.ndarray:
    """A soft low note that swells and fades, so it can be played end to end without a click."""
    t = t_of(seconds)
    x = np.sin(2 * np.pi * freq * t) + 0.4 * np.sin(2 * np.pi * freq * 1.5 * t) + 0.2 * np.sin(2 * np.pi * freq * 2 * t)
    swell = (1 - depth) + depth * (0.5 - 0.5 * np.cos(2 * np.pi * pulse_hz * t))
    return x * swell * env(len(t), 0.25, 0.25)


def two_notes(f1: float, f2: float, make) -> np.ndarray:
    gap = np.zeros(int(0.03 * SR))
    return np.concatenate([make(f1), gap, make(f2)])


def build(name: str, cue: str) -> np.ndarray:
    if name == "glass":
        return {"got_it": lambda: bell(1900, 0.09, decay=40, partials=(1.0, 2.7), amps=(1.0, 0.3)),
                "thinking": lambda: hum(196, 1.2, 1.6, 0.35),
                "done": lambda: two_notes(784, 1175, lambda f: bell(f, 0.22, decay=9)),
                "error": lambda: two_notes(659, 440, lambda f: bell(f, 0.24, decay=8, partials=(1.0, 1.5), amps=(1.0, 0.3)))}[cue]()
    if name == "ship":
        return {"got_it": lambda: sweep(1500, 2300, 0.06) * 0.8,
                "thinking": lambda: hum(110, 1.2, 2.5, 0.55) + 0.25 * hum(165, 1.2, 2.5, 0.55),
                "done": lambda: np.concatenate([sweep(520, 780, 0.12), np.zeros(int(0.02 * SR)), sweep(780, 1170, 0.18)]),
                "error": lambda: np.concatenate([sweep(900, 600, 0.12), np.zeros(int(0.02 * SR)), sweep(600, 330, 0.2)])}[cue]()
    if name == "calm":
        return {"got_it": lambda: tone(880, 0.07, warmth=0.2),
                "thinking": lambda: hum(147, 1.2, 1.0, 0.25),
                "done": lambda: two_notes(440, 587, lambda f: tone(f, 0.2, detune=1.5, warmth=0.25)),
                "error": lambda: two_notes(392, 294, lambda f: tone(f, 0.22, detune=1.5, warmth=0.25))}[cue]()
    raise KeyError(name)


def to_pcm(x: np.ndarray, peak_db: float) -> bytes:
    x = np.asarray(x, dtype=np.float64)
    x = x / (np.max(np.abs(x)) + 1e-12) * (10 ** (peak_db / 20))
    return np.round(x * 32767).astype("<i2").tobytes()


def make(out: Path) -> list[Path]:
    written = []
    for name in SETS:
        d = out / name
        d.mkdir(parents=True, exist_ok=True)
        for cue in CUES:
            f = d / f"{cue}.pcm"
            f.write_bytes(to_pcm(build(name, cue), PEAK_DB[cue]))
            written.append(f)
    return written


if __name__ == "__main__":
    here = Path(__file__).resolve().parents[1] / "sounds" / "sets"
    for f in make(here):
        print(f.relative_to(here.parent.parent), f.stat().st_size, "bytes")
