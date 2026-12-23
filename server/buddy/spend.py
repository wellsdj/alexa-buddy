"""What Buddy's thinking costs: one line per Claude call, added up by day, month, model and kind of work.

Claude (Anthropic) charges per token. Every call Buddy makes reports how many tokens it used, so Buddy can keep
its own running total and answer "what have I spent?" without anyone opening the Anthropic website.

The prices below are ESTIMATES (dollars per million tokens), not read from Anthropic. The total is Buddy's own
count: it can differ a little from the real bill, and it only sees calls made by this server. It never stops
anything by itself; it only measures. Change the numbers in PRICES when Anthropic changes its prices.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date
from pathlib import Path

log = logging.getLogger("buddy.spend")

# (input, output) dollars per million tokens, by the start of the model name. First match wins.
PRICES: list[tuple[str, tuple[float, float]]] = [
    ("groq/", (0.0, 0.0)),  # Groq's free plan: counted as calls, not money
    ("claude-haiku-5", (0.10, 0.50)),  # (23 Dec 2026, from their price list: it was counted at ten times this)
    ("claude-haiku", (1.0, 5.0)),
    ("claude-sonnet-5", (2.0, 10.0)),
    ("claude-sonnet", (3.0, 15.0)),
    ("claude-opus", (5.0, 25.0)),
    ("claude-fable", (5.0, 25.0)),
]
DEFAULT_PRICE = (3.0, 15.0)  # an unknown model is counted at the middle price rather than for free
CACHE_READ = 0.1    # reading cached prompt text costs a tenth of the normal input price
CACHE_WRITE = 1.25  # saving it into the cache costs a quarter more, once
USD_TO_GBP = 0.79   # only used to say the total in pounds; an estimate


def price_of(model: str) -> tuple[float, float]:
    m = (model or "").lower()
    for start, p in PRICES:
        if m.startswith(start):
            return p
    return DEFAULT_PRICE


def cost_usd(model: str, usage: dict) -> float:
    """Dollars for one call, from the usage block Claude sends back."""
    pin, pout = price_of(model)
    fresh = int(usage.get("input_tokens") or 0)
    read = int(usage.get("cache_read_input_tokens") or 0)
    wrote = int(usage.get("cache_creation_input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    return (fresh * pin + read * pin * CACHE_READ + wrote * pin * CACHE_WRITE + out * pout) / 1_000_000


def say_money(usd: float) -> str:
    """Dollars as a short spoken amount in pounds: "about 3 pence", "about 12 pence", "about 1 pound 40"."""
    gbp = max(0.0, usd) * USD_TO_GBP
    if gbp < 0.01:
        return "less than a penny"
    if gbp < 1:
        return f"about {round(gbp * 100)} pence"
    pounds = int(gbp)
    pence = round((gbp - pounds) * 100)
    if pence >= 100:
        pounds, pence = pounds + 1, 0
    unit = "pound" if pounds == 1 else "pounds"
    return f"about {pounds} {unit}" + (f" {pence:02d}" if pence else "")


class SpendMeter:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "spend.jsonl"
        self.days: dict[str, float] = {}               # "2026-12-18" -> dollars
        self.kinds: dict[str, dict[str, float]] = {}   # month -> kind -> dollars
        self.tokens: dict[str, dict[str, int]] = {}    # month -> {"in","cached","out","calls"}
        self._load()

    @staticmethod
    def _today() -> str:
        return date.today().isoformat()

    def _add(self, day: str, kind: str, usd: float, usage: dict) -> None:
        self.days[day] = self.days.get(day, 0.0) + usd
        month = day[:7]
        k = self.kinds.setdefault(month, {})
        k[kind] = k.get(kind, 0.0) + usd
        t = self.tokens.setdefault(month, {"in": 0, "cached": 0, "out": 0, "calls": 0})
        t["in"] += int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
        t["cached"] += int(usage.get("cache_read_input_tokens") or 0)
        t["out"] += int(usage.get("output_tokens") or 0)
        t["calls"] += 1

    def _load(self) -> None:
        try:
            lines = self.path.read_text().splitlines()
        except OSError:
            return
        for line in lines:
            try:
                r = json.loads(line)
                usage, model = r.get("usage") or {}, str(r.get("model", ""))  # counted again at today's prices, which were put right
                self._add(str(r["day"]), str(r.get("kind", "talk")), cost_usd(model, usage) if model and usage else float(r["usd"]), usage)
            except (ValueError, KeyError, TypeError):
                continue  # a damaged line is skipped, never fatal

    def record(self, model: str, usage: dict | None, kind: str = "talk") -> float:
        """Count one Claude call. Returns its cost in dollars. Never raises: counting must not break an answer."""
        try:
            usage = dict(usage or {})
            usd = cost_usd(model, usage)
            day = self._today()
            self._add(day, kind, usd, usage)
            line = {"t": round(time.time(), 1), "day": day, "model": model, "kind": kind, "usd": round(usd, 6),
                    "usage": {k: usage[k] for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                                    "cache_creation_input_tokens") if usage.get(k)}}
            with self.path.open("a") as f:
                f.write(json.dumps(line) + "\n")
            return usd
        except Exception as e:  # noqa: BLE001
            log.debug("couldn't count a Claude call: %s", e)
            return 0.0

    def today(self) -> float:
        return self.days.get(self._today(), 0.0)

    def month(self) -> float:
        m = self._today()[:7]
        return sum(v for d, v in self.days.items() if d.startswith(m))

    def summary(self) -> dict:
        m = self._today()[:7]
        t = self.tokens.get(m, {"in": 0, "cached": 0, "out": 0, "calls": 0})
        total_in = t["in"] + t["cached"]
        return {
            "today_usd": round(self.today(), 4), "month_usd": round(self.month(), 4),
            "today_gbp": round(self.today() * USD_TO_GBP, 3), "month_gbp": round(self.month() * USD_TO_GBP, 3),
            "by_kind_usd": {k: round(v, 4) for k, v in sorted(self.kinds.get(m, {}).items())},
            "calls": t["calls"], "tokens_in": total_in, "tokens_out": t["out"],
            "cached_share": round(t["cached"] / total_in, 3) if total_in else 0.0,
            "estimate": True,
        }

    def spoken(self) -> str:
        if not self.path.exists() or not self.tokens:
            return "I haven't counted anything yet. I'll start now."
        return (f"I make it {say_money(self.today())} today and {say_money(self.month())} this month. "
                f"That's my own count, so the real bill could be a little different.")


_meters: dict[str, SpendMeter] = {}


def get(settings) -> SpendMeter:
    """One meter per data folder, shared by every part of Buddy that talks to Claude."""
    key = str(settings.data_dir)
    m = _meters.get(key)
    if m is None:
        m = _meters[key] = SpendMeter(settings.data_dir)
    return m
