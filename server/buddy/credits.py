"""A running count of the ElevenLabs credits Buddy spends today, so one chatty day can't use up the month.

Every character sent to ElevenLabs is counted (half a credit each on the Flash voice, one on the others).
Once today's total reaches the daily budget, ElevenLabs is treated as unavailable until midnight and the free
offline voice (Piper) speaks instead. Recordings already saved still play, because they cost nothing.

Dec 2026: the voice "ran out" for the day after a single long chat. The account wasn't
empty: Buddy's own fixed cap (2,000 a day) had tripped, and on the Starter plan (30,000 a month) even that cap was
twice what the month can really give. So the budget now follows the account: what's left this month, shared over
the days until it resets (a quiet day leaves more for the next ones). And as a day's share runs low, the long
things (stories, rundowns, announcements) go to the free voice first, so the back-and-forth keeps Buddy's voice.
"""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import date
from pathlib import Path

log = logging.getLogger("buddy.credits")


MIN_DAY = 300       # a day's share never drops below this (a short chat still gets Buddy's voice)
MAX_DAY = 4000      # nor goes above this after a run of quiet days
SAVE_FROM = 0.6     # past this much of today's share, long things go to the free voice
LONG_CHARS = 220    # "long": a story, a rundown, an announcement


class CreditMeter:
    def __init__(self, settings):
        self.settings = settings
        self.path: Path = settings.data_dir / "credits.json"
        self.day = ""
        self.credits = 0.0
        self.tripped_logged = False
        self.account: dict = {}  # {"used", "limit", "resets", "left_at_start", "day"} from ElevenLabs
        self._load()

    def _today(self) -> str:
        return date.today().isoformat()

    def _load(self) -> None:
        try:
            d = json.loads(self.path.read_text())
            self.day, self.credits = str(d.get("day", "")), float(d.get("credits", 0))
            self.account = d.get("account") if isinstance(d.get("account"), dict) else {}
        except (OSError, ValueError, TypeError):
            self.day, self.credits = "", 0.0
        self._roll()

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps({"day": self.day, "credits": round(self.credits, 1),
                                             **({"account": self.account} if self.account else {})}))
        except OSError:
            pass

    def set_account(self, used, limit, resets) -> None:
        """What ElevenLabs says about the month (checked about once an hour). The day's share is worked out from
        what was left when today began, so it stays steady through the day."""
        try:
            used, limit, resets = float(used), float(limit), float(resets or 0)
        except (TypeError, ValueError):
            return
        if limit <= 0:
            return
        self._roll()
        acct = dict(self.account)
        if acct.get("day") != self.day or "left_at_start" not in acct or acct.get("limit") != limit:
            acct["left_at_start"] = max(0.0, limit - (used - self.credits))  # before today's spending
            acct["day"] = self.day
        acct.update({"used": used, "limit": limit, "resets": resets})
        self.account = acct
        self._save()

    def days_left(self, now: float | None = None) -> int:
        resets = float(self.account.get("resets") or 0)
        now = time.time() if now is None else now
        if resets <= now:
            return 0
        return max(1, math.ceil((resets - now) / 86400))

    def fair_share(self, now: float | None = None) -> int | None:
        """What's left this month (as today began), shared over the days until it resets."""
        if not self.account or self.account.get("day") != self.day:
            return None
        days = self.days_left(now)
        if days <= 0:
            return None
        return int(float(self.account.get("left_at_start", 0)) / days)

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
        self._save()
        if self.over() and not self.tripped_logged:
            self.tripped_logged = True
            log.warning("today's voice budget (%d credits) is used up: the free offline voice takes over until "
                        "midnight", self.budget())

    def budget(self) -> int:
        """Today's share. daily_credit_budget 0 = no limit. With credit_spread on (the default) and the account known,
        it's the month's leftovers shared over the days left; otherwise the fixed daily_credit_budget."""
        try:
            fixed = int(self.settings["daily_credit_budget"])
        except (KeyError, TypeError, ValueError):
            fixed = 0
        if fixed <= 0:
            return 0
        try:
            spread = bool(self.settings["credit_spread"])
        except (KeyError, TypeError):
            spread = False
        fair = self.fair_share() if spread else None
        if fair is None:
            return fixed
        return max(MIN_DAY, min(MAX_DAY, fair))

    def saving(self) -> bool:
        """Today's share is running low: keep Buddy's voice for the back-and-forth."""
        b = self.budget()
        return b > 0 and self.today() >= b * SAVE_FROM

    def allows(self, text: str) -> bool:
        """May this be said in Buddy's ElevenLabs voice? Not when the day's share is gone, and once it's running low,
        not the long things (a story, a rundown, an announcement): those take the free voice instead."""
        if self.over():
            return False
        return not (self.saving() and len((text or "").strip()) > LONG_CHARS)

    def today(self) -> float:
        self._roll()
        return self.credits

    def over(self) -> bool:
        b = self.budget()
        return b > 0 and self.today() >= b

    def status(self) -> dict:
        out = {"today": round(self.today()), "budget": self.budget(), "over": self.over(), "saving": self.saving()}
        if self.account:
            out.update({"month_left": max(0, round(float(self.account.get("limit", 0)) -
                                                   float(self.account.get("used", 0)))),
                        "month_limit": round(float(self.account.get("limit", 0))), "days_left": self.days_left()})
        return out

    def say(self) -> str:
        """In words, for "how are my voice credits?" and "check yourself"."""
        st = self.status()
        if not st["budget"]:
            return f"I've used {st['today']} voice credits today, and there's no daily limit set."
        line = f"I've used {st['today']} of today's {st['budget']} voice credits"
        if "month_left" in st:
            line += (f", and {st['month_left']:,} of {st['month_limit']:,} are left this month, with "
                     f"{st['days_left']} days until it resets")
        line += "."
        if st["over"]:
            line += " For the rest of today I'm on my free backup voice."
        elif st["saving"]:
            line += " It's running low, so long things like stories go in my backup voice."
        return line


_meters: dict[str, CreditMeter] = {}


def get(settings) -> CreditMeter:
    """One meter per data folder, shared by the plain voice and the live voice."""
    key = str(settings.data_dir)
    m = _meters.get(key)
    if m is None or m.settings is not settings:
        m = _meters[key] = CreditMeter(settings)
    return m
