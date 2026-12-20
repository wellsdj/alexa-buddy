"""Stocks: a watch list said out loud ("how are my stocks?"), and the price of anything by name.

Dec 2026, asked for by voice. Prices come from Yahoo Finance's public chart data (no key, nothing about
the user is sent: only the ticker). Buddy reads the numbers and never says what to buy or sell.
The list is saved on this Mac only, in data/stocks.json.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

import httpx

log = logging.getLogger("buddy.stocks")

CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
SEARCH = "https://query1.finance.yahoo.com/v1/finance/search"
AGENT = "Mozilla/5.0 (Macintosh) BuddyVoiceAssistant/2.0"
GOOD_EXCHANGES = ("LSE", "NMS", "NYQ", "NGM", "NCM", "ASE", "PCX", "BTS", "CCC", "FGI", "SNP", "DJI", "NIM", "CXI")
# Names people say that a search gets wrong or that have no company behind them.
KNOWN = {"ftse": "^FTSE", "ftse 100": "^FTSE", "the ftse": "^FTSE", "ftse 250": "^FTMC", "s&p": "^GSPC",
         "s and p": "^GSPC", "s&p 500": "^GSPC", "s and p 500": "^GSPC", "nasdaq": "^IXIC", "dow": "^DJI",
         "dow jones": "^DJI", "bitcoin": "BTC-USD", "ethereum": "ETH-USD", "gold": "GC=F", "oil": "BZ=F",
         "pound": "GBPUSD=X", "the pound": "GBPUSD=X", "dollar": "GBPUSD=X"}
MAX_LIST = 20


class StockError(Exception):
    pass


def _money(value: float, currency: str, kind: str = "") -> str:
    """How a price is said: "14.26 pounds", "337.76 dollars", "10,685 points"."""
    if kind == "INDEX":
        return f"{value:,.0f} points"
    c = (currency or "").upper()
    if currency == "GBp" or c == "GBX":  # London prices are in pence
        return f"{value / 100:,.2f} pounds" if value >= 100 else f"{value:,.1f}p"
    word = {"USD": "dollars", "GBP": "pounds", "EUR": "euros"}.get(c, c.lower())
    return f"{value:,.2f} {word}".strip()


def tidy_name(name: str, symbol: str = "") -> str:
    """"TESCO  ORD 6 1/3P" -> "Tesco", "Apple Inc." -> "Apple", "Bitcoin USD" -> "Bitcoin"."""
    n = re.sub(r"\s+(?:ord(?:inary)?\b.*|[0-9]+\s*[0-9/]*p\b.*)$", "", name or "", flags=re.I)
    n = re.sub(r"\b(?:inc|plc|ltd|limited|corp|corporation|holdings|group|company|co|sa|ag|nv|se)\b\.?", "", n, flags=re.I)
    n = re.sub(r"\s+(?:usd|gbp|eur)$", "", n.strip(" ,.-"), flags=re.I).strip(" ,.-")
    if n.isupper():  # "ROLLS-ROYCE" -> "Rolls-Royce", but "FTSE" and "BP" stay as they're said
        n = " ".join(w.title() if len(w) > 4 else w for w in n.split())
    return n or symbol


class Stocks:
    def __init__(self, data_dir, client: httpx.AsyncClient | None = None):
        self.path = Path(data_dir) / "stocks.json"
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0),
                                                  headers={"User-Agent": AGENT})
        self._cache: dict[str, tuple[float, dict]] = {}

    # ---- the watch list ----
    def watching(self) -> list[dict]:
        try:
            d = json.loads(self.path.read_text())
            return [x for x in d.get("watch", []) if isinstance(x, dict) and x.get("symbol")]
        except (OSError, ValueError):
            return []

    def _save(self, items: list[dict]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"watch": items}, indent=1))
        tmp.replace(self.path)

    async def add(self, name: str) -> dict:
        q = await self.quote(name)
        items = self.watching()
        if any(x["symbol"] == q["symbol"] for x in items):
            return dict(q, already=True)
        if len(items) >= MAX_LIST:
            raise StockError("the watch list is full")
        items.append({"symbol": q["symbol"], "name": q["name"]})
        self._save(items)
        return q

    def remove(self, name: str) -> dict | None:
        items, key = self.watching(), (name or "").strip().lower()
        for x in items:
            if key in (x["symbol"].lower(), x["name"].lower()) or key in x["name"].lower():
                items.remove(x)
                self._save(items)
                return x
        return None

    # ---- prices ----
    async def symbol(self, name: str) -> str:
        key = (name or "").strip().lower().rstrip("?.")
        if not key:
            raise StockError("say which one")
        if key in KNOWN:
            return KNOWN[key]
        raw = name.strip()
        if raw.isupper() and " " not in raw and len(raw) <= 10:
            return raw  # said as a ticker ("AAPL", "RR.L", "^FTSE")
        r = await self.client.get(SEARCH, params={"q": name, "quotesCount": 6, "newsCount": 0})
        r.raise_for_status()
        quotes = [q for q in (r.json().get("quotes") or []) if q.get("symbol") and
                  q.get("quoteType") in ("EQUITY", "ETF", "INDEX", "CRYPTOCURRENCY", "MUTUALFUND", "FUTURE")]
        if not quotes:
            raise StockError(f"I couldn't find {name}")
        good = [q for q in quotes if q.get("exchange") in GOOD_EXCHANGES]
        pick = (good or quotes)[0]  # the best match on a main exchange (not an over-the-counter copy)
        return pick["symbol"]

    async def quote(self, name: str) -> dict:
        sym = await self.symbol(name)
        hit = self._cache.get(sym)
        if hit and time.time() - hit[0] < 120:
            return hit[1]
        r = await self.client.get(CHART.format(symbol=sym), params={"range": "1d", "interval": "1d"})
        if r.status_code == 404:
            raise StockError(f"I couldn't find {name}")
        r.raise_for_status()
        res = (r.json().get("chart") or {}).get("result") or []
        if not res:
            raise StockError(f"no price for {name}")
        m = res[0].get("meta") or {}
        price, prev = m.get("regularMarketPrice"), m.get("chartPreviousClose") or m.get("previousClose")
        if price is None:
            raise StockError(f"no price for {name}")
        q = {"symbol": sym, "name": tidy_name(m.get("longName") or m.get("shortName") or name, sym),
             "price": float(price), "previous": float(prev) if prev else None, "currency": m.get("currency") or "",
             "kind": str(m.get("instrumentType") or ""), "at": m.get("regularMarketTime")}
        self._cache[sym] = (time.time(), q)
        return q

    @staticmethod
    def say(q: dict) -> str:
        line = f"{q['name'] or q['symbol']} is at {_money(q['price'], q['currency'], q.get('kind', ''))}"
        if q.get("previous"):
            change = (q["price"] - q["previous"]) / q["previous"] * 100
            if abs(change) < 0.05:
                line += ", about level on the day"
            else:
                line += f", {'up' if change > 0 else 'down'} {abs(change):.1f} percent on the day"
        return line + "."

    async def rundown(self) -> str:
        items = self.watching()
        if not items:
            return "You're not watching any stocks yet. Say \"add Apple to my stocks\" to start a list."
        lines = []
        for x in items[:8]:
            try:
                lines.append(self.say(await self.quote(x["symbol"])).rstrip("."))
            except (StockError, httpx.HTTPError, ValueError) as e:
                log.info("stock %s failed: %s", x["symbol"], e)
                lines.append(f"{x['name']}: no price just now")
        more = f" And {len(items) - 8} more on the list." if len(items) > 8 else ""
        return "; ".join(lines) + "." + more
