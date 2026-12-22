"""One number, straight away: money from one currency to another at today's rate, and sums."""
from __future__ import annotations

import ast
import logging
import math
import operator
import time

import httpx

from .. import intents
from .base import Reply

log = logging.getLogger("buddy.convert")
RATES = "https://api.frankfurter.dev/v1/latest"  # the European Central Bank's daily rates; free, no key
KEEP_S = 6 * 3600
NAMES = {"GBP": ("pound", "pounds"), "USD": ("US dollar", "US dollars"), "EUR": ("euro", "euros"), "JPY": ("yen", "yen"),
         "AUD": ("Australian dollar", "Australian dollars"), "CAD": ("Canadian dollar", "Canadian dollars")}
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"sqrt": math.sqrt, "round": round, "abs": abs}


def work_out(sum_: str) -> float:
    """A sum, and nothing but a sum (never eval: the words come from outside)."""
    def go(n):
        if isinstance(n, ast.Expression):
            return go(n.body)
        if isinstance(n, ast.Constant) and type(n.value) in (int, float):
            return n.value
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](go(n.operand))
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Pow):
            a, b = go(n.left), go(n.right)
            if abs(b) > 100 or abs(a) > 1e6:
                raise ValueError("too big")
            return a ** b
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](go(n.left), go(n.right))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS and len(n.args) == 1:
            return _FUNCS[n.func.id](go(n.args[0]))
        raise ValueError("not a sum")
    text = str(sum_).replace("×", "*").replace("÷", "/").replace("^", "**").replace(",", "").replace("£", "")
    if len(text) > 200:
        raise ValueError("too long")
    try:
        return go(ast.parse(text.strip(), mode="eval"))
    except (SyntaxError, ZeroDivisionError, OverflowError, RecursionError) as e:
        raise ValueError("that sum doesn't work out") from e


def say_number(x: float) -> str:
    if isinstance(x, complex) or not math.isfinite(x):
        raise ValueError("that sum doesn't work out")
    if abs(x - round(x)) < 1e-9:
        return f"{int(round(x)):,}"
    return f"{x:,.2f}" if abs(x) >= 1 else f"{x:.4g}"


def say_money(x: float, code: str) -> str:
    x = round(x, 2) if abs(x) < 100 else round(x)
    if code == "GBP":
        return f"£{x:,.2f}" if x != int(x) else f"£{int(x):,}"
    one, many = NAMES.get(code, (code, code))
    return f"{say_number(x)} {one if x == 1 else many}"


class ConvertSkill:
    TOOLS = [{"type": "function", "function": {
        "name": "convert", "description": "Money into another currency at today's rate (amount, from, to), or any sum "
        "(sum: '17.5/100*240'). Use it for every conversion and every sum that isn't trivial, and say the one number.",
        "parameters": {"type": "object", "properties": {
            "amount": {"type": "number"},
            "from": {"type": "string", "description": "3-letter code, e.g. USD"},
            "to": {"type": "string", "description": "3-letter code; GBP if they didn't say"},
            "sum": {"type": "string", "description": "numbers and + - * / ** ( ) sqrt() round() only"}}}}}]

    rates_client: httpx.AsyncClient | None = None  # tests put a fake here
    _rates: dict | None = None

    async def _rate(self, a: str, b: str) -> tuple[float, str]:
        self._rates = self._rates or {}
        at, rate, day = self._rates.get((a, b), (0.0, 0.0, ""))
        if time.time() - at < KEEP_S:
            return rate, day
        if self.rates_client is None:
            self.rates_client = httpx.AsyncClient(timeout=httpx.Timeout(6.0, connect=3.0))
        r = await self.rates_client.get(RATES, params={"base": a, "symbols": b})
        r.raise_for_status()
        d = r.json()
        rate, day = float(d["rates"][b]), str(d.get("date", ""))
        self._rates[(a, b)] = (time.time(), rate, day)
        return rate, day

    async def intent_sum(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        try:
            return Reply(f"{say_number(work_out(it.args['sum']))}.", intent=it.name)
        except ValueError:
            return None

    async def intent_money(self, it: intents.Intent, conv, ctx: dict) -> Reply | None:
        _, said, _ = await self.tool_convert(it.args, conv, ctx)
        return Reply(said, intent=it.name) if said else None

    async def tool_convert(self, a: dict, conv, ctx: dict) -> tuple[str, str, list]:
        plain = intents.plain(str(ctx.get("said") or ""))  # nothing else was asked: the number is the whole answer
        if a.get("sum"):
            said = say_number(work_out(a["sum"]))
            return f"{a['sum']} = {said}", f"{said}." if plain else "", []
        src, dst = str(a.get("from") or "").upper()[:3], str(a.get("to") or "GBP").upper()[:3]
        if not src or a.get("amount") is None:
            return "error: give amount and from, or a sum", "", []
        amount = float(a["amount"])
        if src == dst:
            return f"that's the same currency: {say_money(amount, dst)}", "", []
        try:
            rate, day = await self._rate(src, dst)
        except (httpx.HTTPError, KeyError, ValueError) as e:
            log.info("no exchange rate for %s to %s: %s", src, dst, e)
            return "error: the exchange rate isn't available. Use web_search for today's rate, then give one number", "", []
        said = say_money(amount * rate, dst)
        return (f"{amount:g} {src} = {said} (1 {src} = {rate:g} {dst}, rate of {day})",
                f"That's about {said}." if plain else "", [])
