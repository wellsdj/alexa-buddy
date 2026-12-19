"""The Buddy 2 opening: a big sound-and-voice introduction, played when you say "introduce v2" (or "introduce version two").

The finished sound (boom, music, Rupert's voice, a second boom) is the user's own file in data/launch/buddy2.mp3. It is
never part of the repo (their sound files stay on their Mac). No file there, and Buddy says so instead.
It does NOT play by itself: not when the desk unit is plugged in, not at any other time.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

log = logging.getLogger("buddy.launch")

NAME = "buddy2"

# What the recording says (also what shows in the chat, and what Buddy remembers having said).
TEXT = ("Hello. I'm Buddy. And today... I'm something new. Version two. I'm quicker. I remember more. "
        "I can work on real projects beside you, and I'll tell you when something matters. "
        "I began as a voice on your desk. Now I'm a friend who learns how you like things done. "
        "Thank you for building me. Let's begin.")


class Launch:
    def __init__(self, data_dir):
        self.dir = Path(data_dir)

    @property
    def path(self) -> Path:
        return self.dir / "launch" / f"{NAME}.mp3"

    def ready(self) -> bool:
        """The recording is on this Mac."""
        return self.path.is_file()

    def _state(self) -> dict:
        try:
            return json.loads((self.dir / "launch.json").read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def mark_played(self) -> None:
        state = self._state()
        state["times"] = int(state.get("times") or 0) + 1
        state["last"] = int(time.time())
        try:
            (self.dir / "launch.json").write_text(json.dumps(state, indent=2))
        except OSError:
            log.warning("couldn't note that the opening was played")

    def status(self) -> dict:
        state = self._state()
        return {"ready": self.ready(), "times_played": int(state.get("times") or 0)}
