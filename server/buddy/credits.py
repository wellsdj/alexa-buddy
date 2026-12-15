"""A running count of the ElevenLabs credits Buddy spends today, so one chatty day can't use up the month.

Every character sent to ElevenLabs is counted (half a credit each on the Flash voice, one on the others).
Once today's total reaches the daily budget, ElevenLabs is treated as unavailable until midnight and the free
offline voice (Piper) speaks instead. Recordings already saved still play, because they cost nothing.
"""
from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

log = logging.getLogger("buddy.credits")


class CreditMeter:
    def __init__(self, settings):
        self.settings = settings
        self.path: Path = settings.data_dir / "credits.json"
        self.day = ""
        self.credits = 0.0
        self.tripped_logged = False
        self._load()

    def _today(self) -> str:
        return date.today().isoformat()

    def _load(self) -> None:
        try:
            d = json.loads(self.path.read_text())
            self.day, self.credits = str(d.get("day", "")), float(d.get("credits", 0))
        except (OSError, ValueError, TypeError):
            self.day, self.credits = "", 0.0
        self._roll()

    def _roll(self) -> None:
        today = self._today()
        if self.day != today:
            self.day, self.credits, self.tripped_logged = today, 0.0, False

    def per_char(self) -> float:
        model = str(self.settings["elevenlabs_model"]).lower()
        return 0.5 if ("flash" in model or "turbo" in model) else 1.0

    def add(self, chars: int) -> None:
        """Count text that has just been sent to ElevenLabs."""
        self._roll()
        self.credits += max(0, int(chars)) * self.per_char()
        try:
            self.path.write_text(json.dumps({"day": self.day, "credits": round(self.credits, 1)}))
        except OSError:
            pass
        if self.over() and not self.tripped_logged:
            self.tripped_logged = True
            log.warning("today's voice budget (%d credits) is used up: the free offline voice takes over until "
                        "midnight", self.budget())

    def budget(self) -> int:
        try:
            return int(self.settings["daily_credit_budget"])
        except (KeyError, TypeError, ValueError):
            return 0

    def today(self) -> float:
        self._roll()
        return self.credits

    def over(self) -> bool:
        b = self.budget()
        return b > 0 and self.today() >= b

    def status(self) -> dict:
        return {"today": round(self.today()), "budget": self.budget(), "over": self.over()}


_meters: dict[str, CreditMeter] = {}


def get(settings) -> CreditMeter:
    """One meter per data folder, shared by the plain voice and the live voice."""
    key = str(settings.data_dir)
    m = _meters.get(key)
    if m is None or m.settings is not settings:
        m = _meters[key] = CreditMeter(settings)
    return m
