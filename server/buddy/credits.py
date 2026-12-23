"""A running count of the ElevenLabs credits Buddy spends today, so one chatty day can't use up the month.

Every character sent to ElevenLabs is counted, at the price the account is really charged (learned from it: see RATE).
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

# What a character costs. 23 Dec 2026: Buddy counted the list price (half a credit) while ElevenLabs charged a fifth, so the
# day's share "ran out" at 8 in the morning with more than half of it unspent. It starts from what was measured, then learns
# from the account: how far ElevenLabs' own total moved against the characters sent. Never above the list price, so something
# else using the account can't make Buddy's own voice look dearer than it is.
RATE = 0.2          # the Flash voice, measured
LIST_RATE = 0.5     # the most it can be
LEAST_RATE = 0.1
LEARN_CHARS = 500   # fewer than this between two looks at the account says too little


class CreditMeter:
    def __init__(self, settings):
        self.settings = settings
        self.path: Path = settings.data_dir / "credits.json"
        self.day = ""
        self.chars = 0              # sent today
        self.total = 0              # sent ever (for learning the price)
        self.rate: dict = {}        # {"model", "per_char", "used", "total"}: the price learned, and where it was last looked at
        self.tripped_logged = False
        self.account: dict = {}  # {"used", "limit", "resets", "left_at_start", "day"} from ElevenLabs
        self._load()

    def _today(self) -> str:
        return date.today().isoformat()

    def _load(self) -> None:
        try:
            d = json.loads(self.path.read_text())
            self.day = str(d.get("day", ""))
            # (a file from before 23 Dec 2026 has no characters, only credits at the old price)
            self.chars = int(d["chars"] if "chars" in d else float(d.get("credits", 0)) / LIST_RATE)
            self.total = int(d.get("total", 0))
            self.rate = d.get("rate") if isinstance(d.get("rate"), dict) else {}
            self.account = d.get("account") if isinstance(d.get("account"), dict) else {}
        except (OSError, ValueError, TypeError):
            self.day, self.chars = "", 0
        self._roll()

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps({"day": self.day, "credits": round(self.credits, 1),
                                             "chars": self.chars, "total": self.total, "rate": self.rate,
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
        self._learn(used)
        acct = dict(self.account)
        if acct.get("day") != self.day or "left_at_start" not in acct or acct.get("limit") != limit:
            acct["left_at_start"] = max(0.0, limit - (used - self.credits))  # before today's spending
            acct["day"] = self.day
        acct.update({"used": used, "limit": limit, "resets": resets})
        self.account = acct
        self._save()

    @property
    def credits(self) -> float:
        """Spent today."""
        return self.chars * self.per_char()

    def _flash(self) -> bool:
        model = str(self.settings["elevenlabs_model"]).lower()
        return "flash" in model or "turbo" in model

    def _learn(self, used: float) -> None:
        """The real price, from how far the account's own total moved since the last look."""
        model = str(self.settings["elevenlabs_model"])
        if not self._flash():
            return
        r = self.rate
        if r.get("model") != model or used < r.get("used", 0) or self.total < r.get("total", 0):  # new voice model, or a new month
            keep = {"per_char": r["per_char"]} if r.get("model") == model and "per_char" in r else {}
            self.rate = {"model": model, "used": used, "total": self.total, **keep}
            return
        sent = self.total - r["total"]
        if sent < LEARN_CHARS:
            return
        seen = max(LEAST_RATE, min(LIST_RATE, (used - r["used"]) / sent))
        price = round((r.get("per_char", RATE) + seen) / 2, 3)  # (halfway: one odd hour shouldn't swing it)
        if abs(price - r.get("per_char", RATE)) >= 0.02:
            log.info("the voice costs %.2f credits a character now (ElevenLabs' total against what was sent)", price)
        self.rate = {"model": model, "used": used, "total": self.total, "per_char": price}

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
            self.day, self.chars, self.tripped_logged = today, 0, False

    def per_char(self) -> float:
        if not self._flash():
            return 1.0
        learned = self.rate.get("per_char") if self.rate.get("model") == str(self.settings["elevenlabs_model"]) else None
        return float(learned or RATE)

    def add(self, chars: int) -> None:
        """Count text that has just been sent to ElevenLabs."""
        self._roll()
        self.chars += max(0, int(chars))
        self.total += max(0, int(chars))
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
