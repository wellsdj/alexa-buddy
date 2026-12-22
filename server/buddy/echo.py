"""Taking the radio's sound out of what the mic heard (Plan S, phase 2b).

The Mac knows exactly what it sent to the desk unit's radio: Buddy's own voice, and the music. The mic hears that sound
again a moment later, changed by the room, mixed with whatever Wells says. Subtracting a delayed, scaled copy of what
was sent leaves his voice much clearer for the speech-to-text step.

How: `EchoReference` keeps the sound sent in the order the radio plays it. `clean` then finds the delay by comparing
the mic with that sound (GCC-PHAT, which isn't fooled by the music's own colour), and runs a normalised least-mean-squares
(NLMS) adaptive filter over the whole sentence, twice, so it has settled before it matters. Safety first: if the music
isn't found in the mic, nothing changes; and any 32 ms where the "cleaned" sound would be louder than the mic's own, the mic's
own is used. Plain numpy on the Mac: a little CPU while a sentence is cleaned (about a second at most for a long one),
nothing on the desk unit, and nothing is stored.
"""
from __future__ import annotations

import time
from collections import deque

import numpy as np

SR = 16000            # the mic's rate (and the rate the reference is kept at)
MAX_LAG_S = 2.5       # how late the radio's sound may reach the mic (the board buffers the music a little)
TAPS = 512            # 32 ms of room: the early echo that matters
PRE_TAPS = 16         # a few taps before the found delay, for a delay found slightly late
BLOCK = 128           # the filter learns every 8 ms
MU = 0.3              # how fast it keeps learning (0 to 1), after its head start
PEAK_Z = 8.0          # the delay's peak must stand this many deviations above the rest to be believed
MIN_REF_RMS = 0.002   # a reference quieter than this (full scale 1.0) isn't playing
KEEP_S = 20.0         # how much sent sound is kept


def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) if len(x) else 0.0


def estimate_lag(mic16: np.ndarray, ref: np.ndarray, max_lag_s: float = MAX_LAG_S) -> int | None:
    """How many samples later the sound in `ref` shows up in the mic, or None when it isn't there.
    `ref` ends at the same moment as the mic's sentence; it may start earlier (history before the sentence)."""
    n, m = len(mic16), len(ref)
    if n < SR // 2 or m < 1 or _rms(ref[-n:]) < MIN_REF_RMS:
        return None
    mic = mic16.astype(np.float32) / 32768.0
    hist = max(0, m - n)  # samples of ref before the sentence starts
    size = 1 << int(np.ceil(np.log2(n + m)))
    M = np.fft.rfft(mic, size)
    X = np.fft.rfft(ref.astype(np.float32), size)
    cross = M * np.conj(X)
    cross /= np.abs(cross) + 1e-9  # phase only: a sharp peak whatever the music sounds like
    r = np.fft.irfft(cross, size)
    # r[k] = sum_t mic[t + k] * ref[t]. The echo is mic[i] ~ ref[hist + i - lag], so its peak is at k = lag - hist (mod size).
    top = int(min(max_lag_s * SR, hist + n))
    ks = (np.arange(0, top + 1) - hist) % size
    seg = r[ks]
    spread = float(np.std(r)) + 1e-12
    i = int(np.argmax(np.abs(seg)))
    z = (abs(float(seg[i])) - float(np.mean(r))) / spread
    if z < PEAK_Z or seg[i] <= 0:
        return None
    return i


def _aligned(ref: np.ndarray, n: int, lag: int) -> np.ndarray:
    """The reference lined up with the mic: out[i] is what was sent `lag` samples before mic sample i."""
    m = len(ref)
    hist = m - n
    idx = hist + np.arange(n) - lag
    out = np.zeros(n, np.float32)
    ok = (idx >= 0) & (idx < m)
    out[ok] = ref[idx[ok]]
    return out


def _first_guess(d: np.ndarray, r: np.ndarray) -> np.ndarray:
    """The room's response in one go: the best least-squares fit of `d` from `r` over the whole sentence (the voice,
    which has nothing to do with the music, mostly averages out). It gives the NLMS filter a head start, because music is
    "coloured" sound, which plain NLMS is slow to learn from."""
    n, L = len(d), TAPS
    size = 1 << int(np.ceil(np.log2(2 * n)))
    R = np.fft.rfft(r.astype(np.float64), size)
    D = np.fft.rfft(d.astype(np.float64), size)
    auto = np.fft.irfft(R * np.conj(R), size)[:L]            # auto[k] = sum_i r[i] r[i-k]
    cross = np.fft.irfft(D * np.conj(R), size)[:L]           # cross[j] = sum_i d[i] r[i-j]
    idx = np.abs(np.subtract.outer(np.arange(L), np.arange(L)))
    A = auto[idx] + np.eye(L) * (1e-3 * auto[0] + 1e-9)
    try:
        return np.linalg.solve(A, cross)
    except np.linalg.LinAlgError:
        return np.zeros(L)


def _nlms(d: np.ndarray, r: np.ndarray, passes: int = 2) -> np.ndarray:
    """Block NLMS: learns how the room changes `r` into what's in `d`, and returns d minus that (the error)."""
    n, L = len(d), TAPS
    w = _first_guess(d, r)
    d64 = d.astype(np.float64)
    r64 = np.concatenate([np.zeros(L - 1), r.astype(np.float64)])
    err = np.zeros(n)
    for _ in range(passes):
        for k in range(0, n - BLOCK + 1, BLOCK):
            seg = r64[k:k + BLOCK + L - 1]  # reference for this block, with L-1 samples of history
            y = np.convolve(seg, w, "valid")
            e = d64[k:k + BLOCK] - y
            err[k:k + BLOCK] = e
            pr = float(np.mean(seg * seg))
            pe = float(np.mean(e * e))
            if pr < 1e-8:
                continue
            g = np.correlate(seg, e, "valid")[::-1]  # g[j] = sum_i e[i] * r[k + i - j]
            w += MU * g / (BLOCK * (L * pr + 2.0 * L * pe) + 1e-9)
    tail = n - n % BLOCK
    if tail < n:
        err[tail:] = d64[tail:] - np.convolve(r64[tail:n + L - 1], w, "valid")
    return err


def clean(mic16: np.ndarray, ref: np.ndarray, max_lag_s: float = MAX_LAG_S) -> tuple[np.ndarray, dict]:
    """The mic's sentence with the radio's sound taken out. Returns (int16 sound, info). info["lag"] is the delay found in
    samples (None: not found, and the sound is returned unchanged); info["erle_db"] is how much quieter the sentence got
    while the radio was playing (voice included: less than the echo alone)."""
    info = {"lag": None, "erle_db": 0.0}
    lag = estimate_lag(mic16, ref, max_lag_s)
    if lag is None:
        return mic16, info
    n = len(mic16)
    d = mic16.astype(np.float32) / 32768.0
    r = _aligned(ref.astype(np.float32), n, max(0, lag - PRE_TAPS))
    e = _nlms(d, r)
    out = d.astype(np.float64).copy()
    before = after = 0.0
    for k in range(0, n, BLOCK):
        sl = slice(k, min(n, k + BLOCK))
        pd, pe = float(np.sum(d[sl].astype(np.float64) ** 2)), float(np.sum(e[sl] ** 2))
        if _rms(r[sl]) >= MIN_REF_RMS:
            before += pd
            after += min(pd, pe)
        if pe <= pd:
            out[sl] = e[sl]
    info["lag"] = int(lag)
    info["erle_db"] = float(round(10 * np.log10((before + 1e-12) / (after + 1e-12)), 1))
    return np.clip(np.round(out * 32768), -32768, 32767).astype(np.int16), info


class EchoReference:
    """What was sent to the radio, laid out in the order it plays: a stream sent in a burst (faster than it plays) queues
    up behind the one before, so its place in time is where the radio will really play it (give or take the board's own
    buffer, which `clean` finds as the delay)."""

    def __init__(self, keep_s: float = KEEP_S, clock=time.monotonic):
        self.keep_s = keep_s
        self._clock = clock
        self._chunks: deque = deque()  # (start_time, float32 samples at 16 kHz)
        self._end = -1e9

    def add(self, pcm: bytes, rate: int, now: float | None = None) -> None:
        if not pcm or rate <= 0:
            return
        now = self._clock() if now is None else now
        x = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype="<i2").astype(np.float32) / 32768.0
        if rate != SR:
            if rate == 2 * SR:
                x = x[: len(x) - len(x) % 2].reshape(-1, 2).mean(axis=1)
            else:
                x = np.interp(np.arange(0, len(x), rate / SR), np.arange(len(x)), x).astype(np.float32)
        start = round(max(now, self._end) * SR) / SR  # on a whole sample, so two looks at it always line up
        self._chunks.append((start, x))
        self._end = start + len(x) / SR
        while self._chunks and self._chunks[0][0] + len(self._chunks[0][1]) / SR < self._end - self.keep_s:
            self._chunks.popleft()

    def seconds_held(self) -> float:
        return sum(len(x) for _, x in self._chunks) / SR

    def recent(self, now: float | None = None, within_s: float = 6.0) -> bool:
        """Was anything sent lately (so the mic may be hearing it)?"""
        now = self._clock() if now is None else now
        return bool(self._chunks) and now - self._end < within_s

    def window(self, t_end: float, seconds: float) -> np.ndarray:
        """The sound that played in the `seconds` before time `t_end`, silence where nothing did."""
        n = int(seconds * SR)
        out = np.zeros(n, np.float32)
        t0 = t_end - seconds
        for start, x in list(self._chunks):  # (a copy: more may be sent while this looks)
            a = int(round((start - t0) * SR))
            lo, hi = max(0, a), min(n, a + len(x))
            if hi > lo:
                out[lo:hi] = x[lo - a:hi - a]
        return out

    def clean(self, mic16: np.ndarray, t_end: float | None = None) -> tuple[np.ndarray, dict]:
        """Clean a sentence the mic heard that ended at `t_end` (now, if not given)."""
        t_end = self._clock() if t_end is None else t_end
        if len(mic16) < SR // 2 or not self.recent(t_end):
            return mic16, {"lag": None, "erle_db": 0.0}
        ref = self.window(t_end, len(mic16) / SR + MAX_LAG_S)
        return clean(mic16, ref)
