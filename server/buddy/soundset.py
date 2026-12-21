"""Buddy's sound language (Plan S 4a): four short cues, each always meaning the same thing.

    got_it    a soft tick: "heard you, on it" (played when an answer will take a moment)
    thinking  a quiet hum while Claude works; it stops the moment speech starts
    done      a rising two-note: finished
    error     a falling two-note: that didn't work
(The fifth, "listening", is the turn-on sound you already have.)

Three made-up sets live in sounds/sets/<set>/<cue>.pcm (tools/make_sounds.py makes them: 16 kHz mono 16-bit, nothing
downloaded). The setting `sound_set` is "off" until you've listened on the /sounds page and picked one.
"""
from __future__ import annotations

import io
import wave
from pathlib import Path

import numpy as np

SOUNDS = Path(__file__).resolve().parent.parent / "sounds" / "sets"
CUES = ("got_it", "thinking", "done", "error")
RATE = 16000
GAIN = 0.7  # under Buddy's voice: the cues are made quiet already, and the board's volume applies on top


def sets() -> list[str]:
    return sorted(d.name for d in SOUNDS.iterdir() if d.is_dir()) if SOUNDS.is_dir() else []


def pcm(name: str, cue: str) -> bytes:
    """The cue's raw sound, or b"" when the set or cue doesn't exist (also for anything that isn't a plain name)."""
    if name not in sets() or cue not in CUES:
        return b""
    f = SOUNDS / name / f"{cue}.pcm"
    try:
        raw = f.read_bytes()
    except OSError:
        return b""
    x = np.frombuffer(raw[: len(raw) - len(raw) % 2], dtype="<i2")
    return (x * GAIN).astype("<i2").tobytes()


def wav(name: str, cue: str) -> bytes:
    """The same cue as a WAV file, so the /sounds page can play it in the browser."""
    raw = pcm(name, cue)
    if not raw:
        return b""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(raw)
    return buf.getvalue()
