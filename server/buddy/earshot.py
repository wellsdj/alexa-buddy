"""The last five minutes, for "hey buddy, did you hear that?".

Speech near the desk unit is kept as sound, in memory only: never on disk, never sent anywhere, and gone after five
minutes or a restart. Nothing is written down until he asks. Then the newest pieces are checked against his voiceprint,
and only his own words are transcribed (on this Mac): what anyone else said is never repeated, or even transcribed.
"""
from __future__ import annotations

import re
import time
from collections import deque

import numpy as np

SR = 16000
KEEP_S = 300.0        # nothing older than this is kept
GAP_S = 0.9           # this much quiet ends a piece
MIN_S, MAX_S = 0.8, 20.0
LOOK_BACK = 8         # the newest pieces checked when asked

ASKS = re.compile(
    r"^\W*(?:(?:so|sorry|wait|um+|uh+|okay|ok|and|well)\b\W*)*(?:"
    r"(?:did|do|have|were) you (?:hear|heard|catch|get|listening to|follow) (?:that|what i (?:just )?said|me|any of that)(?: just now| then)?|"
    r"what did i (?:just )?say(?: (?:just now|then|before that))?|"
    r"(?:answer|do) what i (?:just )?said(?: just now)?"
    r")\W*$", re.I)


class Earshot:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.pieces: deque[tuple[float, np.ndarray]] = deque()  # (when it ended, the sound)
        self._now: list[np.ndarray] = []
        self._quiet = self._speech = self._len = 0.0

    def feed(self, pcm: np.ndarray, speaking: bool) -> None:
        self._forget()
        s = len(pcm) / SR
        if not speaking and not self._now:
            return
        self._now.append(pcm.copy())
        self._len += s
        if speaking:
            self._speech += s
            self._quiet = 0.0
        else:
            self._quiet += s
        if self._quiet >= GAP_S or self._len >= MAX_S:
            self.close()

    def close(self) -> None:
        """What was being said is a finished piece (or too short to be one)."""
        if self._speech >= MIN_S:
            self.pieces.append((self.clock(), np.concatenate(self._now)))
        self._now, self._quiet, self._speech, self._len = [], 0.0, 0.0, 0.0

    def _forget(self) -> None:
        while self.pieces and self.clock() - self.pieces[0][0] > KEEP_S:
            self.pieces.popleft()

    def clear(self) -> None:
        self.pieces.clear()
        self._now, self._quiet, self._speech, self._len = [], 0.0, 0.0, 0.0

    def newest(self) -> list[np.ndarray]:
        self._forget()
        return [pcm for _, pcm in list(self.pieces)[::-1][:LOOK_BACK]]
