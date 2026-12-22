"""Silero VAD (v4, from openWakeWord's release) plus an end-of-speech tracker."""
from __future__ import annotations

import threading

import numpy as np
import onnxruntime as ort

from .config import MODELS_DIR

ort.disable_telemetry_events()  # it has its own reporter to Microsoft, which also crashed Python on closing (22 Dec 2026)

CHUNK = 512  # 32 ms at 16 kHz, the size Silero v4 is tuned for


class _VadModel:
    _instance: "_VadModel | None" = None
    _lock = threading.Lock()

    def __init__(self):
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(MODELS_DIR / "silero_vad.onnx"), sess_options=opts, providers=["CPUExecutionProvider"])

    @classmethod
    def shared(cls) -> "_VadModel":
        with cls._lock:
            if cls._instance is None:
                cls._instance = _VadModel()
            return cls._instance


class StreamingVad:
    def __init__(self):
        self.model = _VadModel.shared()
        self.reset()

    def reset(self) -> None:
        self.h = np.zeros((2, 1, 64), dtype=np.float32)
        self.c = np.zeros((2, 1, 64), dtype=np.float32)
        self.pending = np.zeros(0, dtype=np.float32)

    def feed(self, pcm: np.ndarray) -> list[float]:
        """int16 PCM in, one speech probability per 32 ms chunk out."""
        self.pending = np.concatenate([self.pending, pcm.astype(np.float32) / 32768.0])
        probs = []
        sr = np.array(16000, dtype=np.int64)
        while len(self.pending) >= CHUNK:
            chunk, self.pending = self.pending[:CHUNK], self.pending[CHUNK:]
            out, self.h, self.c = self.model.session.run(
                None, {"input": chunk[None, :], "sr": sr, "h": self.h, "c": self.c})
            probs.append(float(out.ravel()[0]))
        return probs


class Endpointer:
    """Decides when a spoken command has finished.

    speech starts after `start_chunks` consecutive voiced chunks; it ends after
    `silence_ms` of unvoiced audio. Gives up if nobody speaks within `no_speech_s`.
    """

    def __init__(self, silence_ms: int = 800, no_speech_s: float = 6.0, max_s: float = 15.0,
                 on: float = 0.5, off: float = 0.35, start_chunks: int = 2, keep: float = 0.5,
                 ignore_s: float = 0.0, patience_start_s: float = 0.0, patience_ramp_s: float = 30.0,
                 patience_cap_ms: int = 0):
        """patience_*: the longer someone has been talking, the longer a pause must be before it counts as the end.
        Up to patience_start_s of speech the pause stays silence_ms; after that it grows in a straight line over
        patience_ramp_s more seconds to patience_cap_ms, and stays there. patience_start_s = 0 switches it off.
        on: how speech-like a sound must be to START counting as talking (lower for quiet voices).
        keep / off: once talking, a sound must reach keep to count as still talking, and anything under
        off counts as quiet. Kept separate so a gentle start doesn't let room noise keep it listening."""
        self.chunk_s = CHUNK / 16000
        self.silence_chunks = max(1, int(silence_ms / 1000 / self.chunk_s))
        self.no_speech_chunks = int(no_speech_s / self.chunk_s)
        self.max_chunks = int(max_s / self.chunk_s)
        self.on, self.off, self.start_chunks, self.keep = on, off, start_chunks, max(on, keep)
        self.silence_ms = silence_ms
        self.patience_start_s = max(0.0, patience_start_s)
        self.patience_ramp_s = max(1.0, patience_ramp_s)
        self.patience_cap_ms = max(silence_ms, int(patience_cap_ms))
        self.extra_ms = 0  # a pause stretched once for a half-sentence (see hold)
        self.chunks = 0
        self.voiced_run = 0
        self.silent_run = 0
        self.started = False
        self.speech_chunks = 0
        self.peak = 0.0  # the most speech-like moment heard (shows why a quiet voice was missed)
        # The first moment isn't listened to (the chime, and the last of Buddy's own voice in the room).
        self.ignore_chunks = int(ignore_s / self.chunk_s)
        self.hidden_chunks = 0  # speech-like chunks while ignoring (you may talk over the chime)

    def pause_needed_ms(self) -> int:
        """How long a pause must last to end the turn right now (grows when they have been talking a while)."""
        if not self.patience_start_s or self.patience_cap_ms <= self.silence_ms:
            return self.silence_ms + self.extra_ms
        over = self.speech_seconds - self.patience_start_s
        if over <= 0:
            return self.silence_ms + self.extra_ms
        frac = min(1.0, over / self.patience_ramp_s)
        return int(self.silence_ms + (self.patience_cap_ms - self.silence_ms) * frac) + self.extra_ms

    def hold(self, ms: int) -> None:
        """The words so far stop on "my" or "to": wait this much longer before deciding they've finished. It lasts until
        they talk again."""
        self.extra_ms = max(0, int(ms))

    def update(self, probs: list[float]) -> str | None:
        """Returns None while listening, else 'end', 'timeout' or 'max'."""
        for p in probs:
            self.chunks += 1
            if self.chunks <= self.ignore_chunks:
                # Not trusted (it may be the chime), but noted: if you said it all over the chime, it still
                # counts (carrying on after it is picked up straight away anyway).
                if p >= self.on:
                    self.hidden_chunks += 1
                continue
            self.peak = max(self.peak, p)
            if p >= (self.keep if self.started else self.on):
                self.voiced_run += 1
                self.silent_run = 0
                self.extra_ms = 0  # they carried on: the stretched pause is used up
                self.speech_chunks += 1
                if self.voiced_run >= self.start_chunks:
                    self.started = True
            elif self.started and p >= max(self.on, self.off):
                self.speech_chunks += 1  # a quiet voice: still talking (doesn't count as quiet either)
            elif p < (self.off if self.started else self.on):
                self.voiced_run = 0
                self.silent_run += 1
            if self.started and self.silent_run >= max(1, int(self.pause_needed_ms() / 1000 / self.chunk_s)):
                return "end"
            if (not self.started and self.chunks > self.ignore_chunks and self.hidden_chunks * self.chunk_s >= 0.6
                    and self.silent_run >= self.silence_chunks):
                self.speech_chunks += self.hidden_chunks
                return "end"  # it was all said over the chime, then they stopped
            if not self.started and self.chunks >= self.no_speech_chunks:
                if self.hidden_chunks * self.chunk_s >= 0.6:
                    self.speech_chunks += self.hidden_chunks
                    return "end"  # it was all said over the chime
                return "timeout"
            if self.chunks >= self.max_chunks:
                return "max"
        return None

    @property
    def speech_seconds(self) -> float:
        return self.speech_chunks * self.chunk_s
