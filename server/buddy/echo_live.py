"""Hearing him over the music: the radio's sound taken out of the mic as it comes in, by a filter that never stops learning.

22 Dec 2026, Wells: "when I'm playing music on Spotify, it can barely hear me. I have to ... almost scream right in front of it".
The desk unit only cancels echo at the voice's rate (16 kHz) and music is 32 kHz, so with music on it did nothing. The Mac's
own remover (echo.clean) started from nothing on every 0.12 s slice, with 1.5 s of sound to learn from and 32 ms of room.

This one finds the delay once (the board plays and records from one clock, so it stays put), then follows the room for as long
as the music lasts: a partitioned frequency-domain Kalman filter (Enzner and Vary's), 200 ms of room. It weighs what it learns by
how sure it is, so a voice over the music doesn't throw it off. About 1% of one of the Mac's cores; nothing on the desk unit;
only sound from the last half minute is held, in memory."""
from __future__ import annotations

import time

import numpy as np

from .echo import MAX_LAG_S, MIN_REF_RMS, SR, EchoReference, _rms, estimate_lag

N = 320               # one step: 20 ms, the board's own block
PARTS = 10            # 200 ms of room
A = 0.9995            # how steady the room is taken to be
EARLY = 160           # the filter begins 10 ms before the delay found
LOOK_S = 2.0          # sound compared to find the delay
CHECK_EVERY_S = 2.0   # and to see that it still holds (sooner when the music starts getting through)
SLIPPED_DB = 6.0      # this much less removed than it had been
MOVED = 480           # the delay is somewhere else (30 ms) twice running: start again there
KEEP_S = 32.0
WORSE = 2.0           # louder out than in by this much for a while: it has gone wrong


class LiveCleaner:
    def __init__(self, ref: EchoReference, clock=time.monotonic):
        self.ref, self._clock = ref, clock
        self.end: float | None = None      # the time the newest mic sample was heard, counted in samples
        self.raw = np.zeros(0, np.int16)   # the last LOOK_S as heard
        self.out: list[np.ndarray] = []    # the last KEEP_S cleaned, to match what was recorded
        self.kept = 0
        self.heard: list[np.ndarray] = []  # and as it was heard, to be sure they belong together
        self.lag: int | None = None
        self.since_check = 0
        self.moved = 0
        self.bad = 0.0
        self.db = 0.0                      # how much quieter the mic got lately
        self._fresh()

    def _fresh(self) -> None:
        self.W = np.zeros((PARTS, N + 1), np.complex64)
        self.P = np.full((PARTS, N + 1), 1.0, np.float32)
        self.X = np.zeros((PARTS, N + 1), np.complex64)
        self.S = np.full(N + 1, 1e-4, np.float32)
        self.best = 0.0                    # the most it has been taking out
        self.tail_end = None               # which moment the held spectra belong to

    def _spectra(self, x: np.ndarray, end: float) -> None:
        """Move on one step (x: the newest 2N of what was played)."""
        self.X[1:] = self.X[:-1].copy()
        self.X[0] = np.fft.rfft(x)
        self.tail_end = end

    def _step(self, d: np.ndarray) -> np.ndarray:
        X, P = self.X, self.P
        y = np.fft.irfft((X * self.W).sum(0))[N:]
        e = d - y
        E = np.fft.rfft(np.concatenate([np.zeros(N, np.float32), e])).astype(np.complex64)
        self.S = 0.8 * self.S + 0.2 * (E.real ** 2 + E.imag ** 2)
        X2 = X.real ** 2 + X.imag ** 2
        mu = P / ((X2 * P).sum(0) + 2.0 * self.S + 1e-6)
        g = np.fft.irfft(mu * np.conj(X) * E, axis=1)
        g[:, N:] = 0
        self.W += np.fft.rfft(g, axis=1).astype(np.complex64)
        self.P = A * A * (1 - 0.5 * mu * X2) * P + (1 - A * A) * (self.W.real ** 2 + self.W.imag ** 2) + 1e-7
        return e

    def _slipped(self) -> bool:
        return self.db < self.best - SLIPPED_DB

    def _find(self) -> None:
        self.since_check = 0
        raw = self.raw[-SR:] if self._slipped() else self.raw  # (just the newest: the older half still has the old delay)
        n = len(raw)
        lag = estimate_lag(raw, self.ref.window(self.end, n / SR + MAX_LAG_S))
        if lag is None:
            return
        if self.lag is None:
            self.lag, self.moved = lag, 0
            self._fresh()
        elif abs(lag - self.lag) > MOVED:
            self.moved += 1
            if self.moved >= 2 or self._slipped():
                self.lag, self.moved = lag, 0
                self._fresh()
        else:
            self.moved = 0

    def _keep(self, x: np.ndarray) -> np.ndarray:
        self.out.append(x)
        self.heard.append(self._piece)
        self.kept += len(x)
        while self.kept - len(self.out[0]) > KEEP_S * SR:
            self.kept -= len(self.out.pop(0))
            self.heard.pop(0)
        return x

    def feed(self, piece: np.ndarray, now: float | None = None) -> np.ndarray:
        """The newest slice of the mic, with the radio's sound taken out. Always the same length."""
        now = self._clock() if now is None else now
        n, self._piece = len(piece), piece
        if self.end is None or not -0.5 < now - (self.end + n / SR) < 0.5:
            self.end, self.lag = round(now * SR) / SR - n / SR, None  # the first, or some went missing: count from here
        self.end += n / SR
        self.raw = np.concatenate([self.raw, piece])[-int(LOOK_S * SR):]
        if not self.ref.recent(now, within_s=2.0):
            self.db = 0.0
            return self._keep(piece)  # (nothing playing: what it learned is kept for the next song)
        self.since_check += n
        if len(self.raw) >= SR and self.since_check >= (0.25 if self.lag is None else 0.5 if self._slipped() else CHECK_EVERY_S) * SR:
            self._find()
        if self.lag is None:
            return self._keep(piece)
        d = piece.astype(np.float32) / 32768.0
        out = d.copy()
        whole = n - n % N
        need = whole + N + (PARTS - 1) * N
        last = self.end - (n - whole) / SR
        played = self.ref.window(last - (self.lag - EARLY) / SR, need / SR)
        played = played[-need:] if len(played) >= need else np.concatenate([np.zeros(need - len(played), np.float32), played])
        first = last - whole / SR
        if self.tail_end is None or abs(self.tail_end - first) > 0.5 / SR:  # a gap: fill in what was played before
            for p in range(PARTS - 1):
                self._spectra(played[p * N:(p + 2) * N] if p * N + 2 * N <= need else np.zeros(2 * N, np.float32), first)
        base = (PARTS - 1) * N
        heard = _rms(played) >= MIN_REF_RMS
        for k in range(0, whole, N):
            self._spectra(played[base + k:base + k + 2 * N], first + (k + N) / SR)
            if heard:
                out[k:k + N] = self._step(d[k:k + N])
        was, left = _rms(d), _rms(out)
        self.db += 0.2 * (20 * np.log10((was + 1e-6) / (left + 1e-6)) - self.db)
        self.best = max(self.best * 0.998, self.db)
        self.bad = self.bad + n / SR if left > WORSE * was else 0.0
        if self.bad > 0.3 or not np.isfinite(left):
            self.lag, self.bad = None, 0.0
            self._fresh()
            return self._keep(piece)
        if left > was:
            return self._keep(piece)  # never louder than the mic itself
        return self._keep(np.clip(np.round(out * 32768), -32768, 32767).astype(np.int16))

    def matching(self, audio: np.ndarray) -> "np.ndarray | None":
        """The cleaned copy of this recording, which must be the newest sound heard. None if it isn't exactly that (or it wasn't
        locked on to the music): the caller then cleans it the old way."""
        n = len(audio)
        if not n or n > self.kept or self.lag is None:
            return None
        got, i = 0, len(self.out)
        while got < n:
            i -= 1
            got += len(self.out[i])
        if not np.array_equal(np.concatenate(self.heard[i:])[-n:], audio):
            return None
        return np.concatenate(self.out[i:])[-n:]
